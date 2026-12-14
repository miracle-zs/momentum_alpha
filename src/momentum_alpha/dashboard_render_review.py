from __future__ import annotations

from html import escape

from .dashboard_render_utils import REVIEW_VIEWS, _build_dashboard_room_href, normalize_review_view


def render_dashboard_performance_tab(
    *,
    performance_summary_html: str,
    round_trip_detail_html: str,
    leg_count_aggregate_html: str,
    leg_index_aggregate_html: str,
    stop_slippage_html: str,
) -> str:
    return (
        '<div class="dashboard-tab-panel" data-dashboard-room-content="review">'
        "<section class='section-frame review-analysis-shell'>"
        "<div class='dashboard-section review-summary-strip'>"
        "<div class='review-summary-ribbon'>"
        "<div class='review-summary-copy-block'>"
        "<div class='section-header review-summary-kicker'>TRADE REVIEW SUMMARY</div>"
        "</div>"
        f"<div class='review-summary-ribbon-items'>{performance_summary_html}</div>"
        "</div>"
        "</div>"
        "<div class='review-analysis-main-row'>"
        "<div class='dashboard-section review-analysis-main'>"
        "<div class='review-section-label'>Closed Trade Detail</div>"
        f"<div class='table-scroll'>{round_trip_detail_html}</div>"
        "</div>"
        "</div>"
        "<div class='review-analysis-evidence-grid'>"
        "<div class='dashboard-section review-analysis-card'>"
        "<div class='review-section-label'>By Total Leg Count</div>"
        f"<div class='table-scroll'>{leg_count_aggregate_html}</div>"
        "</div>"
        "<div class='dashboard-section review-analysis-card'>"
        "<div class='review-section-label'>By Leg Index</div>"
        f"<div class='table-scroll'>{leg_index_aggregate_html}</div>"
        "</div>"
        "<div class='dashboard-section review-analysis-card'>"
        "<div class='review-section-label'>Stop Slippage Analysis</div>"
        f"<div class='table-scroll'>{stop_slippage_html}</div>"
        "</div>"
        "</div>"
        "</section>"
        "</div>"
    )


def render_dashboard_review_tabs(active_review_view: str, *, account_range_key: str = "1D") -> str:
    active_review_view = normalize_review_view(active_review_view)
    labels = {
        "overview": "总体复盘",
        "daily": "每日复盘",
    }
    links = "".join(
        (
            f'<a class="dashboard-tab{" is-active" if view == active_review_view else ""}" '
            f'data-dashboard-review-view="{view}" '
            f'{"aria-current=\"page\" " if view == active_review_view else ""}'
            f'href="{_build_dashboard_room_href(room="review", account_range_key=account_range_key, review_view=view)}">{escape(labels[view])}</a>'
        )
        for view in REVIEW_VIEWS
    )
    return (
        '<nav class="dashboard-tabs review-tabs" data-dashboard-section="review-tabs" aria-label="Review views">'
        f"{links}"
        "</nav>"
    )


def render_daily_review_room(*, daily_review_html: str) -> str:
    return (
        '<div class="dashboard-tab-panel" data-dashboard-review-view-content="daily">'
        "<section class='section-frame'>"
        "<div class='section-topbar'>"
        "<div>"
        "<div class='section-header'>每日复盘</div>"
        "<div class='section-subtitle'>UTC+8 08:30 to UTC+8 08:30 trading window</div>"
        "</div>"
        "</div>"
        f"{daily_review_html}"
        "</section>"
        "</div>"
    )


def render_dashboard_review_room(
    *,
    active_review_view: str,
    performance_summary_html: str,
    round_trip_detail_html: str,
    leg_count_aggregate_html: str,
    leg_index_aggregate_html: str,
    stop_slippage_html: str,
    daily_review_html: str,
) -> str:
    active_review_view = normalize_review_view(active_review_view)
    if active_review_view == "daily":
        body_html = render_daily_review_room(daily_review_html=daily_review_html)
    else:
        body_html = render_dashboard_performance_tab(
            performance_summary_html=performance_summary_html,
            round_trip_detail_html=round_trip_detail_html,
            leg_count_aggregate_html=leg_count_aggregate_html,
            leg_index_aggregate_html=leg_index_aggregate_html,
            stop_slippage_html=stop_slippage_html,
        )
    return f"{render_dashboard_review_tabs(active_review_view)}{body_html}"
