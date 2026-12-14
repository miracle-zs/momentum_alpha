from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from statistics import median

from momentum_alpha.runtime_schema import _connect

from .runtime_reads_common import _json_loads


def fetch_leader_history(*, path: Path, limit: int = 10) -> list[dict]:
    if not path.exists():
        return []
    with _connect(path) as connection:
        rows = connection.execute(
            """
            SELECT timestamp, next_leader_symbol AS symbol, 1 AS priority
            FROM signal_decisions
            WHERE next_leader_symbol IS NOT NULL
            UNION ALL
            SELECT timestamp, leader_symbol AS symbol, 0 AS priority
            FROM position_snapshots
            WHERE leader_symbol IS NOT NULL AND source = 'poll'
            ORDER BY timestamp DESC, priority DESC
            LIMIT ?
            """,
            (max(limit, 100),),
        ).fetchall()

    history: list[dict] = []
    previous_symbol: str | None = None
    for timestamp, symbol, _priority in rows:
        if symbol is None or symbol == previous_symbol:
            continue
        history.append({"timestamp": timestamp, "symbol": symbol})
        previous_symbol = symbol
        if len(history) >= limit:
            break
    return history


def fetch_event_pulse_points(
    *,
    path: Path,
    now: datetime,
    since_minutes: int,
    bucket_minutes: int,
    limit: int = 20,
) -> list[dict]:
    if not path.exists():
        return []
    cutoff = now.astimezone(timezone.utc) - timedelta(minutes=since_minutes)
    bucket_seconds = max(bucket_minutes, 1) * 60
    with _connect(path) as connection:
        rows = connection.execute(
            """
            SELECT timestamp FROM signal_decisions WHERE timestamp >= ?
            UNION ALL
            SELECT timestamp FROM broker_orders WHERE timestamp >= ?
            UNION ALL
            SELECT timestamp FROM position_snapshots WHERE timestamp >= ?
            ORDER BY timestamp ASC
            """,
            (
                cutoff.isoformat(),
                cutoff.isoformat(),
                cutoff.isoformat(),
            ),
        ).fetchall()

    counts: dict[str, int] = {}
    for (timestamp_text,) in rows:
        timestamp = datetime.fromisoformat(timestamp_text)
        bucket_start = cutoff + timedelta(
            seconds=int((timestamp - cutoff).total_seconds() // bucket_seconds) * bucket_seconds
        )
        bucket_label = bucket_start.astimezone(timezone.utc).replace(second=0, microsecond=0).isoformat()
        counts[bucket_label] = counts.get(bucket_label, 0) + 1

    return [
        {"bucket": bucket, "event_count": count}
        for bucket, count in sorted(counts.items())[-limit:]
    ]


def summarize_audit_events(
    *,
    path: Path,
    now: datetime,
    since_minutes: int,
    limit: int,
) -> dict:
    cutoff = now.astimezone(timezone.utc) - timedelta(minutes=since_minutes)
    if not path.exists():
        return {"total_events": 0, "counts": {}, "recent_events": [], "latency": {}, "failed_stages": {}}

    samples: dict[str, list[float]] = defaultdict(list)
    failures: Counter[str] = Counter()
    with _connect(path) as connection:
        count_rows = connection.execute(
            """
            SELECT event_type, COUNT(*)
            FROM audit_events
            WHERE timestamp >= ?
            GROUP BY event_type
            ORDER BY event_type
            """,
            (cutoff.isoformat(),),
        ).fetchall()
        event_rows = connection.execute(
            """
            SELECT timestamp, event_type, payload_json, source, decision_id, intent_id
            FROM audit_events
            WHERE timestamp >= ?
            ORDER BY timestamp DESC, id DESC
            LIMIT ?
            """,
            (cutoff.isoformat(), max(limit, 0)),
        ).fetchall()
        for event_type, raw in connection.execute(
            """
            SELECT event_type, payload_json FROM audit_events
            WHERE event_type IN ('poll_tick', 'poll_error') AND timestamp >= ?
            """,
            (cutoff.isoformat(),),
        ):
            payload = _json_loads(raw)
            if "stage_ms" not in payload:  # Historical records predate timing.
                continue
            if event_type == "poll_error":
                failures[payload["failed_stage"]] += 1
                continue
            samples["total"].append(payload["elapsed_ms"])
            samples["start_delay"].append(payload["start_delay_ms"])
            samples["minute_to_finish"].append(payload["start_delay_ms"] + payload["elapsed_ms"])
            for stage, ms in payload["stage_ms"].items():
                samples[stage].append(ms)

    latency = {}
    for stage, values in samples.items():
        values.sort()
        latency[stage] = {
            "samples": len(values),
            "median_ms": median(values),
            "p95_ms": values[ceil(0.95 * len(values)) - 1],
            "max_ms": values[-1],
        }
    counts = {event_type: count for event_type, count in count_rows}
    recent_events = [
        {
            "timestamp": row[0],
            "event_type": row[1],
            "payload": _json_loads(row[2]),
            "source": row[3],
            "decision_id": row[4],
            "intent_id": row[5],
        }
        for row in event_rows
    ]
    return {
        "total_events": sum(counts.values()),
        "counts": counts,
        "recent_events": recent_events,
        "latency": latency,
        "failed_stages": dict(failures),
    }
