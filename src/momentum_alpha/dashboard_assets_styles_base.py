from __future__ import annotations


def _render_dashboard_base_styles() -> str:
    return (
        ".dashboard-tab { display: inline-flex; }\n"
        ".action-button { cursor: pointer; }\n"
        ":where(a, button, summary, select):focus-visible {\n"
        "  outline: 2px solid var(--accent);\n"
        "  outline-offset: 2px;\n"
        "}\n"
    )
