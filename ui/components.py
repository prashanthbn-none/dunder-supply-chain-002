"""Shared presentation and navigation for the SQLite dashboard."""

import inspect
from html import escape

import streamlit as st

STATUS = {"In Transit": "#4F46E5", "Delivered": "#047857", "Delayed": "#B45309", "Missing": "#B91C1C"}
RISK = {"Critical": "#B91C1C", "Warning": "#B45309", "Healthy": "#047857"}
COLORS = STATUS | RISK
NAV = {
    "Overview": "space_dashboard",
    "Shipment Tracker": "local_shipping",
    "Inventory Predictor": "inventory_2",
    "Restock Management": "shopping_cart",
    "Alerts & Exceptions": "notifications",
    "Analytics & Reports": "monitoring",
    "Settings": "settings",
}


def navigate(page, **params):
    st.session_state.page = page
    # Apply drill-down filters before their widgets are created on the next run.
    st.session_state.pending_filters = params
    st.rerun()


def sidebar():
    with st.sidebar:
        st.markdown("### :material/layers: Dunder Mifflin")
        st.caption("Supply Chain Control Tower")
        st.divider()
        for page, icon in NAV.items():
            if page in ("Overview", "Analytics & Reports"):
                st.caption("OPERATIONS" if page == "Overview" else "WORKSPACE")
            if st.button(
                page,
                icon=f":material/{icon}:",
                type="primary" if page == st.session_state.page else "secondary",
                width="stretch",
                key="nav_" + icon,
            ):
                navigate(page)
        st.divider()
        st.toggle(
            "Live updates",
            value=True,
            key="live",
            help="Read SQLite every 15 seconds. No simulations run automatically.",
        )
        st.caption("Every 15 seconds" if st.session_state.live else "Automatic updates paused")


def card(label, value, detail, color, icon, progress=None, target=None, help=None, key=None):
    with st.container(border=True, width="stretch", key="metric_" + (key or icon)):
        st.html(
            f'<div class="stat" style="--accent:{color}"><span>{escape(label)}</span>'
            f"<strong>{escape(str(value))}</strong><small>{escape(detail)}</small></div>"
        )
        if progress is not None:
            st.html(
                f'<div class="track"><i style="background:{color};width:{max(0, min(100, progress * 100))}%"></i></div>'
            )
        if target:
            page, params = target
            if st.button(
                "View records",
                icon=f":material/{icon}:",
                key="open_" + (key or icon),
                help=help,
                type="tertiary",
                width="content",
            ):
                navigate(page, **params)


def badge(value):
    color = COLORS.get(value, "#4338CA")
    return f'<span class="pill" style="color:{color};background:{color}12">{escape(str(value))}</span>'


def search(frame, key, label="Search records"):
    term = st.text_input(label, key=key, icon=":material/search:").strip().casefold()
    if not term or frame.empty:
        return frame
    return frame[
        frame.astype(str).apply(lambda c: c.str.casefold().str.contains(term, regex=False)).any(axis=1)
    ]


def table(frame, key, select=False):
    if frame.empty:
        st.info("No records match this view.")
        return None
    df = frame.reset_index(drop=True).copy()
    if "risky_shipments" in df:
        df["risky_shipments"] = df.risky_shipments.map(lambda r: ", ".join(x["shipment_id"] for x in r))
    config = {}
    for col in df:
        title = col.replace("_", " ").title().replace("Sku", "SKU").replace(" Id", " ID")
        config[col] = title
        if col in ("estimated_cost", "unit_cost"):
            config[col] = st.column_config.NumberColumn(title, format="$%.2f")
        elif col in ("risk_level", "status", "shipment_status"):
            options = list(RISK if col == "risk_level" else STATUS)
            colors = (
                ["red", "orange", "green"] if col == "risk_level" else ["violet", "green", "orange", "red"]
            )
            if (
                hasattr(st.column_config, "MultiselectColumn")
                and "color" in inspect.signature(st.column_config.MultiselectColumn).parameters
            ):
                config[col] = st.column_config.MultiselectColumn(title, options=options, color=colors)
    export = df.to_csv(index=False)
    for col in ("risk_level", "status", "shipment_status"):
        if col in df and isinstance(config[col], dict):
            df[col] = df[col].map(lambda value: [value])
    event = st.dataframe(
        df,
        width="stretch",
        hide_index=True,
        column_config=config,
        key=key,
        on_select="rerun" if select else "ignore",
        selection_mode="single-row",
        height=min(390, 39 + 36 * len(df)),
    )
    st.download_button(
        f"Download CSV · {len(df)} rows",
        export,
        key + ".csv",
        "text/csv",
        key="csv_" + key,
        on_click="ignore",
        width="content",
        icon=":material/download:",
    )
    if select:
        rows = event.selection.rows
        previous = st.session_state.get("selection_" + key)
        st.session_state["selection_" + key] = rows
        if rows and rows != previous and rows[0] < len(frame):
            return frame.iloc[rows[0]]
    return None


def select(label, options, key):
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0]
    return st.selectbox(label, options, key=key)


def done(message):
    st.session_state.notice = message
    st.rerun()
