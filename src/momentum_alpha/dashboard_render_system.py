from __future__ import annotations

from html import escape


def render_dashboard_system_room(
    *,
    diagnostics_html: str,
    warning_list_html: str,
    config_html: str,
    health_items_html: str,
    recent_events_html: str,
    runtime_db_path_display: str,
) -> str:
    return (
        '<div class="dashboard-tab-panel" data-dashboard-room-content="system">'
        "<section class='section-frame system-analysis-shell'>"
        f"{diagnostics_html}"
        f"{warning_list_html}"
        "<div class='system-console-grid'>"
        "<div class='dashboard-section system-health-panel'>"
        "<div class='section-header'>SYSTEM HEALTH</div>"
        "<div class='system-health-path'>"
        f"Runtime DB: {escape(str(runtime_db_path_display or 'n/a'))}"
        "</div>"
        f"<div class='health-grid'>{health_items_html}</div>"
        "</div>"
        "<div class='dashboard-section system-console-card'>"
        "<div class='section-header'>SYSTEM CONFIG</div>"
        f"{config_html}"
        "</div>"
        "</div>"
        "<div class='dashboard-section system-console-events'>"
        "<div class='section-header'>RECENT EVENTS</div>"
        "<div class='section-subtitle'>Actions only · poll heartbeats filtered</div>"
        f"<div class='event-list'>{recent_events_html}</div>"
        "</div>"
        "</section>"
        "</div>"
    )

def render_dashboard_system_tab(
    *,
    diagnostics_html: str,
    warning_list_html: str,
    config_html: str,
    health_items_html: str,
    recent_events_html: str,
    runtime_db_path_display: str,
) -> str:
    return render_dashboard_system_room(
        diagnostics_html=diagnostics_html,
        warning_list_html=warning_list_html,
        config_html=config_html,
        health_items_html=health_items_html,
        recent_events_html=recent_events_html,
        runtime_db_path_display=runtime_db_path_display,
    )
