from __future__ import annotations

from html import escape

from .dashboard_assets import DASHBOARD_JS_ASSET_PATH, render_dashboard_head, render_dashboard_scripts
from .dashboard_common import normalize_account_range
from .dashboard_data import build_dashboard_timeseries_payload, build_trade_leg_count_aggregates, build_trade_leg_index_aggregates
from .dashboard_render_panels import (
    _build_account_metrics_panel,
    _build_account_snapshot_panel,
    _build_execution_flow_panel,
    _build_live_account_risk_panel,
    _build_live_core_lines_panel,
    _render_timeline_svg,
    render_cosmic_identity_panel,
    render_daily_review_panel,
)
from .dashboard_render_tables import (
    render_closed_trades_table,
    render_position_cards,
    render_stop_slippage_table,
    render_trade_leg_count_aggregate_table,
    render_trade_leg_index_aggregate_table,
)
from .dashboard_render_utils import (
    DASHBOARD_ROOMS,
    DISPLAY_TIMEZONE,
    DISPLAY_TIMEZONE_NAME,
    LEGACY_DASHBOARD_TAB_TO_ROOM,
    REVIEW_VIEWS,
    _build_dashboard_room_href,
    _format_duration_seconds,
    _format_metric,
    _format_pct_value,
    format_timestamp_for_display,
    normalize_dashboard_room,
    normalize_review_view,
)
from .dashboard_view_model import _compute_account_range_stats, build_position_details, build_trader_summary_metrics


from .dashboard_render_live import (
    render_dashboard_execution_tab,
    render_dashboard_live_room,
    render_dashboard_overview_tab,
)
from .dashboard_render_review import (
    render_daily_review_room,
    render_dashboard_performance_tab,
    render_dashboard_review_room,
    render_dashboard_review_tabs,
)
from .dashboard_render_system import render_dashboard_system_room, render_dashboard_system_tab
def _build_execution_mode(config: dict) -> tuple[str, str]:
    venue = "TESTNET" if config.get("testnet") else "PROD"
    order_mode = "LIVE" if config.get("submit_orders") else "DRY RUN"
    state = "danger" if venue == "PROD" and order_mode == "LIVE" else "warning"
    return f"{venue} {order_mode}", state


_RECENT_SIGNAL_ACTION_TYPES = {"base_entry", "add_on", "add_on_skipped", "add_on_shadow", "stop_update"}
_RECENT_AUDIT_ACTION_TYPES = {
    "broker_submit",
    "broker_replace",
    "user_stream_event",
    "account_flow_insert_error",
    "poll_error",
}


def _build_recent_action_detail(event_type: str, payload: dict, *, source: str | None = None) -> str:
    parts: list[str] = []
    source_label = str(source or "").strip()
    if source_label:
        parts.append(source_label)
    if event_type in {"broker_submit", "broker_replace"}:
        responses = payload.get("responses")
        if isinstance(responses, list):
            parts.append(f"responses={len(responses)}")
        return " · ".join(parts) if parts else "broker action"
    if event_type == "user_stream_event":
        symbol = payload.get("symbol")
        status = payload.get("order_status") or payload.get("execution_type") or payload.get("event_type")
        if symbol:
            parts.append(str(symbol))
        if status:
            parts.append(str(status))
        return " · ".join(parts) if parts else "user stream event"
    if event_type == "account_flow_insert_error":
        error = payload.get("error") or payload.get("message")
        if error:
            parts.append(str(error))
        return " · ".join(parts) if parts else "account flow error"
    if event_type == "poll_error":
        error = payload.get("error") or payload.get("message")
        if error:
            parts.append(str(error))
        return " · ".join(parts) if parts else "poll error"
    symbol = payload.get("symbol")
    stop_price = payload.get("stop_price")
    blocked_reason = payload.get("blocked_reason")
    if symbol:
        parts.append(str(symbol))
    if stop_price is not None:
        parts.append(f"stop={stop_price}")
    if blocked_reason:
        parts.append(str(blocked_reason))
    return " · ".join(parts) if parts else "action"


def _build_recent_action_events_html(*, recent_signal_decisions: list[dict], recent_events: list[dict]) -> str:
    action_events: list[dict] = []
    for decision in recent_signal_decisions:
        decision_type = str(decision.get("decision_type") or "")
        if decision_type not in _RECENT_SIGNAL_ACTION_TYPES:
            continue
        payload = decision.get("payload") or {}
        action_events.append(
            {
                "timestamp": decision.get("timestamp"),
                "event_type": decision_type,
                "detail": _build_recent_action_detail(decision_type, payload, source=decision.get("source")),
            }
        )
    for event in recent_events:
        event_type = str(event.get("event_type") or "")
        if event_type not in _RECENT_AUDIT_ACTION_TYPES:
            continue
        payload = event.get("payload") or {}
        action_events.append(
            {
                "timestamp": event.get("timestamp"),
                "event_type": event_type,
                "detail": _build_recent_action_detail(event_type, payload, source=event.get("source")),
            }
        )
    action_events.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    rendered_events = action_events[:12]
    return "".join(
        f"<div class='event-item'>"
        f"<span class='event-type'>{escape(str(event['event_type']))}</span>"
        f"<span class='event-time'>{escape(format_timestamp_for_display(event['timestamp']))}</span>"
        f"<span class='event-detail'>{escape(str(event['detail']) if event.get('detail') else '-')}</span></div>"
        for event in rendered_events
    ) or "<div class='event-item empty'>No recent action events</div>"


def normalize_dashboard_tab(value: str | None) -> str:
    room = normalize_dashboard_room(value)
    return {"live": "overview", "review": "performance", "system": "system"}[room]


def render_dashboard_room_nav(
    active_room: str,
    *,
    account_range_key: str = "1D",
    review_view: str = "overview",
) -> str:
    active_room = normalize_dashboard_room(active_room)
    review_view = normalize_review_view(review_view)
    labels = {
        "live": "实时监控室",
        "review": "复盘室",
        "system": "系统状态室",
    }
    links = "".join(
        (
            f'<a class="dashboard-tab{" is-active" if room == active_room else ""}" '
            f'data-dashboard-room="{room}" '
            f'{"aria-current=\"page\" " if room == active_room else ""}'
            f'href="{_build_dashboard_room_href(room=room, account_range_key=account_range_key, review_view=review_view)}">{escape(labels[room])}</a>'
        )
        for room in DASHBOARD_ROOMS
    )
    return (
        '<nav class="dashboard-tabs" data-dashboard-section="room-nav" aria-label="Dashboard rooms">'
        f"{links}"
        "</nav>"
    )


def render_dashboard_tab_bar(active_tab: str, *, account_range_key: str = "1D") -> str:
    return render_dashboard_room_nav(normalize_dashboard_room(active_tab), account_range_key=account_range_key)


def render_dashboard_shell(
    *,
    health_status: str,
    latest_update_display: str | None,
    execution_mode_label: str,
    execution_mode_state: str,
    active_room: str,
    room_nav_html: str,
    room_content_html: str,
) -> str:
    is_manual_room = active_room == "review"
    refresh_state_classes = ["refresh-indicator"]
    if health_status != "OK":
        refresh_state_classes.extend(["error", "header-refresh-status"])
        refresh_label = "Unable to refresh"
    elif is_manual_room:
        refresh_state_classes.extend(["header-refresh-status", "is-manual"])
        refresh_label = "Manual refresh"
    else:
        refresh_state_classes.append("header-refresh-status")
        refresh_label = "Auto refresh 5s"
    return (
        "<body>"
        "<div class='app'>"
        "<div class='app-shell'>"
        "<header class='header'>"
        "<div class='header-left'>"
        "<div class='logo'>M</div>"
        "<div class='title-group'>"
        "<h1>Momentum Alpha</h1>"
        "<p>Leader Rotation Strategy · Real-time Trading Monitor</p>"
        "</div>"
        "</div>"
        "<div class='header-status' data-dashboard-section='status'>"
        "<div class='header-runtime' data-dashboard-section='toolbar'>"
        f"<div class='status-line'>Last update <strong id='last-updated-text'>{escape(format_timestamp_for_display(latest_update_display))}</strong></div>"
        "<span class='status-divider' aria-hidden='true'></span>"
        f"<div class='{' '.join(refresh_state_classes)}' id='refresh-indicator' aria-live='polite'>"
        "<span class='refresh-dot' aria-hidden='true'></span>"
        f"<span id='refresh-indicator-text'>{escape(refresh_label)}</span>"
        "</div>"
        "<button type='button' class='action-button header-refresh-button' id='manual-refresh-button' title='Refresh dashboard (R)'>"
        "<span aria-hidden='true'>&#8635;</span><span class='action-button-label'>Refresh</span><kbd class='shortcut-hint' aria-hidden='true'>R</kbd>"
        "</button>"
        "</div>"
        f"<div class='mode-badge {escape(execution_mode_state)}'>{escape(execution_mode_label)}</div>"
        f"<div class='status-badge {'ok' if health_status == 'OK' else 'fail'}'>{escape(health_status)}</div>"
        "</div>"
        "</header>"
        f"{room_nav_html}"
        f"<main class='dashboard-tab-shell' data-dashboard-active-room='{active_room}'>{room_content_html}</main>"
        "</div>"
        "</div>"
    )


def render_dashboard_document(
    snapshot: dict,
    strategy_config: dict | None = None,
    active_room: str | None = None,
    active_tab: str | None = None,
    review_view: str | None = None,
    account_range_key: str = "1D",
    use_external_assets: bool = False,
    trade_page: int | None = None,
) -> str:
    room = normalize_dashboard_room(active_room if active_room is not None else active_tab)
    scripts = (
        f'  <script src="{DASHBOARD_JS_ASSET_PATH}" defer></script>\n</body>\n</html>'
        if use_external_assets
        else render_dashboard_scripts()
    )
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        f"{render_dashboard_head(external_stylesheet=use_external_assets, include_charts=room == 'live')}\n"
        f"{render_dashboard_body(snapshot, strategy_config=strategy_config, active_room=active_room, active_tab=active_tab, review_view=review_view, account_range_key=account_range_key, trade_page=trade_page)}"
        f"{scripts}"
    )


def render_dashboard_body(
    snapshot: dict,
    strategy_config: dict | None = None,
    active_room: str | None = None,
    active_tab: str | None = None,
    review_view: str | None = None,
    account_range_key: str = "1D",
    trade_page: int | None = None,
    known_chart_version: str | None = None,
) -> str:
    active_room = normalize_dashboard_room(active_room if active_room is not None else active_tab)
    review_view = normalize_review_view(review_view)
    account_range_key = normalize_account_range(account_range_key)
    runtime = snapshot["runtime"]
    latest_signal = runtime.get("latest_signal_decision") or {}
    config = strategy_config or snapshot.get("strategy_config") or {}
    execution_mode_label, execution_mode_state = _build_execution_mode(config)
    health_status = snapshot["health"]["overall_status"]
    recent_events = snapshot.get("recent_events") or []
    latest_update_display = max(
        [
            timestamp
            for timestamp in (
                runtime.get("latest_tick_result_timestamp"),
                latest_signal.get("timestamp"),
                recent_events[0].get("timestamp") if recent_events else None,
            )
            if timestamp
        ],
        default=None,
    )
    room_nav_html = render_dashboard_room_nav(
        active_room,
        account_range_key=account_range_key,
        review_view=review_view,
    )
    if active_room == "live":
        timeseries = build_dashboard_timeseries_payload(snapshot)
        latest_position_snapshot = runtime.get("latest_position_snapshot") or {}
        latest_account_snapshot = runtime.get("latest_account_snapshot") or {}
        latest_signal_payload = latest_signal.get("payload") or {}
        blocked_reason = latest_signal_payload.get("blocked_reason")
        decision_status = latest_signal.get("decision_type") or "none"
        latest_signal_symbol = latest_signal.get("symbol") or "none"
        latest_signal_time = format_timestamp_for_display(latest_signal.get("timestamp"))
        account_range_stats = _compute_account_range_stats(timeseries["account"])
        leader_history = list(reversed(snapshot.get("leader_history", [])))
        timeline_chart = _render_timeline_svg(events=leader_history)
        equity_value = latest_account_snapshot.get("equity")
        position_details = build_position_details(latest_position_snapshot, equity_value=equity_value)
        position_count = len(position_details)
        protected_position_count = sum(
            1
            for position in position_details
            if position.get("stop_price") not in (None, "", "n/a")
        )
        if position_count == 0:
            stop_coverage_tone = "neutral"
        elif protected_position_count == position_count:
            stop_coverage_tone = "success"
        else:
            stop_coverage_tone = "danger"
        trader_metrics = build_trader_summary_metrics(
            snapshot,
            position_details=position_details,
            range_key=account_range_key,
            timeseries=timeseries,
        )
        account_risk_html = _build_live_account_risk_panel(
            trader_metrics=trader_metrics,
            account_range_stats=account_range_stats,
        )
        live_context = (
            {"label": "Current Leader", "value": str(latest_signal_symbol), "tone": "accent"},
            {"label": "Decision", "value": str(decision_status), "tone": "neutral"},
            {
                "label": "Stops Covered",
                "value": f"{protected_position_count} / {position_count}",
                "tone": stop_coverage_tone,
            },
            {"label": "Last Evaluation", "value": latest_signal_time, "tone": "neutral"},
            {
                "label": "System State",
                "value": str(health_status),
                "tone": "success" if health_status == "OK" else "danger",
            },
        )
        core_lines_html = _build_live_core_lines_panel(
            timeseries["core_live_timeline"],
            account_range_key=account_range_key,
            live_context=live_context,
            known_chart_version=known_chart_version,
        )
        trade_fills = snapshot.get("recent_trade_fills") or []
        recent_broker_orders = snapshot.get("recent_broker_orders") or []
        recent_algo_orders = snapshot.get("recent_algo_orders") or []
        recent_stop_exit_summaries = snapshot.get("recent_stop_exit_summaries") or []
        execution_flow_html = _build_execution_flow_panel(
            recent_broker_orders=recent_broker_orders,
            recent_algo_orders=recent_algo_orders,
            recent_trade_fills=trade_fills,
            recent_stop_exit_summaries=recent_stop_exit_summaries,
        )
        blocked_reason_counts = trader_metrics["signals"].get("blocked_reason_counts", {})
        blocked_reason_summary = ", ".join(
            f"{reason}: {count}"
            for reason, count in blocked_reason_counts.items()
        ) or "No blocked signals"
        blocked_reason_breakdown_html = (
            "<div class='signal-breakdown'>"
            + "".join(
                f"<div class='signal-breakdown-item'><span class='signal-breakdown-label'>{escape(str(reason))}</span><span class='signal-breakdown-count'>{escape(str(count))}</span></div>"
                for reason, count in blocked_reason_counts.items()
            )
            + "</div>"
            if blocked_reason_counts
            else "<div class='signal-breakdown-empty compact'>No blocked signals</div>"
        )
        recent_leader_sequence = [str(item.get("symbol") or "-") for item in leader_history[:5]]
        recent_leader_sequence_html = (
            " \u2192 ".join(recent_leader_sequence)
            if len(recent_leader_sequence) >= 2
            else "insufficient history"
        )
        blocked_reason_summary_html = (
            f'<div class="decision-value" style="margin-bottom:8px;">{escape(blocked_reason_summary)}</div>'
            if blocked_reason_counts
            else ""
        )
        active_signal_html = (
            "<div class='live-support-detail live-signal-detail'>"
            "<div class='decision-grid'>"
            "<div class='decision-item'>"
            "<div class='decision-label'>Decision Type</div>"
            f"<div class='decision-value'>{escape(str(decision_status))}</div>"
            "</div>"
            "<div class='decision-item'>"
            "<div class='decision-label'>Target Symbol</div>"
            f"<div class='decision-value'>{escape(str(latest_signal_symbol))}</div>"
            "</div>"
            "<div class='decision-item'>"
            "<div class='decision-label'>Blocked Reason</div>"
            f"<div class='decision-value'>{escape(str(blocked_reason or 'None'))}</div>"
            "</div>"
            "<div class='decision-item'>"
            "<div class='decision-label'>Decision Time</div>"
            f"<div class='decision-value'>{escape(latest_signal_time)}</div>"
            "</div>"
            "<div class='decision-item'>"
            "<div class='decision-label'>Rotation Count</div>"
            f"<div class='decision-value'>{escape(str(trader_metrics['signals'].get('rotation_count') or 0))}</div>"
            "</div>"
            "<div class='decision-item'>"
            "<div class='decision-label'>Blocked Reasons</div>"
            f"{blocked_reason_summary_html}"
            f"{blocked_reason_breakdown_html}"
            "</div>"
            "</div>"
            "</div>"
        )
        leader_rotation_html = (
            "<div class='live-support-detail live-rotation-detail'>"
            f"<div class='chart-container'>{timeline_chart}</div>"
            "<div class='rotation-summary'>"
            "<div class='rotation-summary-label'>Recent Sequence</div>"
            f"<div class='rotation-summary-value'>{escape(recent_leader_sequence_html)}</div>"
            "</div>"
            "</div>"
        )
        rotation_count = int(trader_metrics["signals"].get("rotation_count") or 0)
        active_signal_summary = f"{decision_status} / {latest_signal_symbol}"
        leader_rotation_summary = f"{latest_signal_symbol} / {rotation_count} rotations"
        positions_summary = (
            f"{position_count} open / {protected_position_count} protected"
            if position_count
            else "No open positions"
        )
        execution_flow_summary = (
            f"{len(trade_fills)} fills / {len(recent_broker_orders)} broker actions"
        )
        room_content_html = render_dashboard_live_room(
            account_risk_html=account_risk_html,
            core_lines_html=core_lines_html,
            active_signal_html=active_signal_html,
            active_signal_summary=active_signal_summary,
            leader_rotation_html=leader_rotation_html,
            leader_rotation_summary=leader_rotation_summary,
            positions_html=render_position_cards(position_details),
            positions_summary=positions_summary,
            execution_flow_html=execution_flow_html,
            execution_flow_summary=execution_flow_summary,
        )
    elif active_room == "review":
        if review_view == "daily":
            room_content_html = render_dashboard_review_tabs(review_view) + render_daily_review_room(
                daily_review_html=render_daily_review_panel(snapshot.get("daily_review_report")),
            )
        else:
            review_metrics = build_trader_summary_metrics(
                snapshot, position_details=[], range_key="ALL", timeseries={},
            )
            recent_stop_exit_summaries = snapshot.get("recent_stop_exit_summaries") or []
            recent_trade_round_trips = snapshot.get("recent_trade_round_trips") or []
            # Only the browser detail table is paged. Metrics and exports use every trade.
            detail_rows = recent_trade_round_trips
            pager = ""
            page_size = 50
            if trade_page is not None and len(detail_rows) > page_size:
                pages = (len(detail_rows) + page_size - 1) // page_size
                page = min(max(1, trade_page), pages)
                detail_rows = detail_rows[(page - 1) * page_size:page * page_size]
                links = []
                for number in sorted({1, page - 1, page, page + 1, pages}):
                    if not 1 <= number <= pages:
                        continue
                    if number == page:
                        links.append(f'<span class="dashboard-tab is-active" aria-current="page">{page}</span>')
                    else:
                        href = _build_dashboard_room_href(
                            room="review", account_range_key=account_range_key, review_view=review_view,
                            extra_query={"trade_page": str(number)},
                        )
                        links.append(f'<a class="dashboard-tab" href="{escape(href)}#trades">{number}</a>')
                pager = '<nav id="trades" aria-label="Closed trade pages">' + "".join(links) + "</nav>"
            closed_trades_html = pager + render_closed_trades_table(detail_rows)
            leg_count_aggregate_html = render_trade_leg_count_aggregate_table(build_trade_leg_count_aggregates(recent_trade_round_trips))
            leg_index_aggregate_html = render_trade_leg_index_aggregate_table(build_trade_leg_index_aggregates(recent_trade_round_trips))
            stop_slippage_html = render_stop_slippage_table(recent_stop_exit_summaries)
            performance_win_rate = review_metrics["performance"].get("win_rate")
            performance_summary_items = [
                ("Win Rate", _format_pct_value(performance_win_rate * 100) if performance_win_rate is not None else "n/a"),
                ("Profit Factor", _format_metric(review_metrics["performance"].get("profit_factor"))),
                ("Expectancy", _format_metric(review_metrics["performance"].get("expectancy"), signed=True)),
                ("Avg Hold", _format_duration_seconds(review_metrics["performance"].get("avg_hold_time_seconds"))),
                ("Closed Trades", str(review_metrics["performance"].get("trade_count") or 0)),
                ("Current Streak", str((review_metrics["performance"].get("current_streak") or {}).get("label") or "n/a")),
                ("Avg Win", _format_metric(review_metrics["performance"].get("avg_win"))),
                ("Avg Loss", _format_metric(review_metrics["performance"].get("avg_loss"), signed=True)),
            ]
            performance_summary_html = "".join(
                (
                    "<div class='review-summary-ribbon-item'>"
                    f"<div class='review-summary-ribbon-label'>{escape(label)}</div>"
                    f"<div class='review-summary-ribbon-value'>{escape(value)}</div>"
                    "</div>"
                )
                for label, value in performance_summary_items
            )
            room_content_html = render_dashboard_review_room(
                active_review_view=review_view,
                daily_review_html="",
                performance_summary_html=performance_summary_html,
                round_trip_detail_html=closed_trades_html,
                leg_count_aggregate_html=leg_count_aggregate_html,
                leg_index_aggregate_html=leg_index_aggregate_html,
                stop_slippage_html=stop_slippage_html,
            )
    else:
        recent_signal_decisions = snapshot.get("recent_signal_decisions") or []
        config_html = (
            f"<div class='config-panel'>"
            f"<div class='config-row'><span class='config-label'>Stop Budget</span><span>{escape(str(config.get('stop_budget_usdt') or 'n/a'))}</span></div>"
            f"<div class='config-row'><span class='config-label'>Entry Window</span><span>{escape(str(config.get('entry_window') or 'n/a'))}</span></div>"
            f"<div class='config-row'><span class='config-label'>Testnet</span><span class='{'config-value-true' if config.get('testnet') else 'config-value-false'}'>{'Yes' if config.get('testnet') else 'No'}</span></div>"
            f"<div class='config-row'><span class='config-label'>Submit Orders</span><span class='{'config-value-true' if config.get('submit_orders') else 'config-value-false'}'>{'Yes' if config.get('submit_orders') else 'No'}</span></div>"
            f"</div>"
        )
        runtime_db_path_display = snapshot.get("runtime_db_file") or "n/a"
        recent_events_html = _build_recent_action_events_html(
            recent_signal_decisions=recent_signal_decisions,
            recent_events=recent_events,
        )
        health_items_html = "".join(
            f"<div class='health-item status-{escape(item['status'].lower())}'>"
            f"<span class='health-status-dot'></span>"
            f"<span class='health-name'>{escape(item['name'])}</span>"
            f"<span class='health-status'>{escape(item['status'])}</span>"
            f"<span class='health-msg'>{escape(item['message'])}</span></div>"
            for item in snapshot["health"]["items"]
        )
        warnings = snapshot.get("warnings", [])
        diagnostics_html = (
            "<div class='dashboard-section system-diagnostics-panel section-body'>"
            "<div class='section-header'>SYSTEM DIAGNOSTICS</div>"
            "<div class='decision-grid'>"
            f"<div class='decision-item'><div class='decision-label'>Health Status</div><div class='decision-value'>{escape(str(health_status))}</div></div>"
            f"<div class='decision-item'><div class='decision-label'>Data Freshness</div><div class='decision-value'>{escape(format_timestamp_for_display(latest_update_display))}</div></div>"
            f"<div class='decision-item'><div class='decision-label'>Warning Count</div><div class='decision-value'>{escape(str(len(warnings)))}</div></div>"
            "</div>"
            "</div>"
        )
        warning_list_html = (
            "<div class='dashboard-section system-warning-panel section-body'>"
            "<div class='section-header'>ACTIVE WARNINGS</div>"
            "<div class='system-warning-list'>"
            + "".join(f"<div class='system-warning-item'>{escape(str(warning))}</div>" for warning in warnings[:5])
            + "</div>"
            "</div>"
            if warnings
            else ""
        )
        room_content_html = render_dashboard_system_room(
            diagnostics_html=diagnostics_html,
            warning_list_html=warning_list_html,
            config_html=config_html,
            health_items_html=health_items_html,
            recent_events_html=recent_events_html,
            runtime_db_path_display=runtime_db_path_display,
        )

    return (
        "<!-- render_dashboard_shell -->"
        + " "
        + render_dashboard_shell(
            health_status=health_status,
            latest_update_display=latest_update_display,
            execution_mode_label=execution_mode_label,
            execution_mode_state=execution_mode_state,
            active_room=active_room,
            room_nav_html=room_nav_html,
            room_content_html=room_content_html,
        )
        + "\n"
    )


def render_dashboard_html(
    snapshot: dict,
    strategy_config: dict | None = None,
    active_room: str | None = None,
    active_tab: str | None = None,
    review_view: str | None = None,
    account_range_key: str = "1D",
    use_external_assets: bool = False,
    trade_page: int | None = None,
) -> str:
    return render_dashboard_document(
        snapshot,
        strategy_config=strategy_config,
        active_room=active_room,
        active_tab=active_tab,
        review_view=review_view,
        account_range_key=account_range_key,
        use_external_assets=use_external_assets,
        trade_page=trade_page,
    )
