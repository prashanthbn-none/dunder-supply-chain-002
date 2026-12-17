"""
Dunder Mifflin Supply Chain Command Center
Streamlit frontend for Checkpoint 1 — Live Shipment Tracker
"""

import streamlit as st
import pandas as pd
import plotly.express as px

# Import backend functions
from backend.shipments import (
    load_shipments,
    get_shipment_kpis,
    filter_shipments,
    update_shipment_status,
    add_shipment,
    get_shipment_history,
    get_shipment_map_data,
    simulate_live_event,
)


# ============================================================
# Page Setup & Theme
# ============================================================
st.set_page_config(
    page_title="Dunder Mifflin Supply Chain",
    page_icon="📦",
    layout="wide",
)

# Custom CSS for status colors
st.markdown(
    """
    <style>
    .status-missing { background-color: #ff4444; color: white; padding: 2px 8px; border-radius: 4px; font-weight: bold; }
    .status-delayed { background-color: #ff8800; color: white; padding: 2px 8px; border-radius: 4px; font-weight: bold; }
    .status-in-transit { background-color: #0088ff; color: white; padding: 2px 8px; border-radius: 4px; font-weight: bold; }
    .status-delivered { background-color: #00aa44; color: white; padding: 2px 8px; border-radius: 4px; font-weight: bold; }
    </style>
    """,
    unsafe_allow_html=True,
)

# Header
st.title("📦 Dunder Mifflin Supply Chain Command Center")
st.caption(
    "*\"That's what she said... about on-time delivery.\"* — Michael Scott  "
    "|  🎯 **SDG 9** Industry, Innovation & Infrastructure  "
    "|  ♻️ **SDG 12** Responsible Consumption & Production  "
    "|  🌍 **SDG 13** Climate Action"
)

# ============================================================
# Load Data
# ============================================================
df = load_shipments()
kpis = get_shipment_kpis(df)


# ============================================================
# Sidebar Controls
# ============================================================
with st.sidebar:
    st.header("🎛️ Controls")

    # --- Live Status Update Form ---
    st.subheader("🔄 Live Status Update")
    with st.form("update_status_form"):
        shipment_ids = df["id"].tolist()
        selected_id = st.selectbox("Shipment ID", shipment_ids, key="sidebar_shipment_id")
        new_status = st.selectbox(
            "New Status",
            ["In Transit", "Delivered", "Delayed", "Missing"],
            key="sidebar_new_status",
        )
        new_location = st.text_input(
            "New Location (optional)",
            placeholder="e.g., Allentown Hub",
            key="sidebar_new_location",
        )
        submitted_update = st.form_submit_button("Update Status", type="primary", use_container_width=True)
        if submitted_update:
            loc = new_location if new_location.strip() else None
            success = update_shipment_status(selected_id, new_status, loc)
            if success:
                st.success(f"✅ Updated {selected_id} → {new_status}")
                st.rerun()
            else:
                st.error("❌ Shipment not found")

    st.divider()

    # --- Dispatch New Shipment Form ---
    st.subheader("📤 Dispatch New Shipment")
    with st.expander("Add Shipment", expanded=False):
        with st.form("add_shipment_form"):
            supplier = st.text_input("Supplier", placeholder="e.g., HammerMill Paper")
            origin = st.text_input("Origin", placeholder="e.g., Utica")
            destination = st.text_input("Destination", placeholder="e.g., Scranton")
            due_date = st.date_input("Due Date")
            submitted_add = st.form_submit_button("Dispatch", type="primary", use_container_width=True)
            if submitted_add:
                if supplier and origin and destination:
                    new_id = add_shipment(supplier, origin, destination, due_date.strftime("%Y-%m-%d"))
                    st.success(f"✅ Created {new_id}: {supplier} → {destination}")
                    st.rerun()
                else:
                    st.error("❌ Please fill all required fields")


# ============================================================
# Top-Level Tabs (Built to Grow for CP 2–4)
# ============================================================
tab1, tab2, tab3, tab4 = st.tabs([
    "🚚 Live Shipment Tracker",
    "📦 Inventory (CP 2)",
    "🤝 Suppliers (CP 3)",
    "🤖 AI Agent (CP 4)",
])

# ============================================================
# TAB 1 — Live Shipment Tracker (Fully Built)
# ============================================================
with tab1:
    # --- KPI Row ---
    st.subheader("📊 Key Performance Indicators")
    kpi_col1, kpi_col2, kpi_col3, kpi_col4 = st.columns(4)
    with kpi_col1:
        st.metric("Total Shipments", kpis["total"])
    with kpi_col2:
        st.metric("🚨 Missing", kpis["missing"], delta_color="inverse")
    with kpi_col3:
        st.metric("⚠️ Delayed", kpis["delayed"], delta_color="inverse")
    with kpi_col4:
        st.metric("✅ On Track", kpis["on_track"])

    st.divider()

    # --- Action Bar ---
    action_col1, action_col2 = st.columns([1, 4])
    with action_col1:
        if st.button("⚡ Simulate Live Update", type="primary", use_container_width=True):
            result = simulate_live_event()
            if result["shipment_id"]:
                st.toast(result["message"], icon="🚚")
            else:
                st.toast(result["message"], icon="ℹ️")
            st.rerun()
    with action_col2:
        st.caption("Simulates a realistic status change on a random active shipment")

    st.divider()

    # --- Filters ---
    filter_col1, filter_col2 = st.columns(2)
    with filter_col1:
        status_options = ["All", "Missing", "Delayed", "In Transit", "Delivered"]
        selected_status = st.selectbox("Filter by Status", status_options, key="filter_status")
    with filter_col2:
        branch_options = ["All"] + sorted(df["to"].unique().tolist())
        selected_branch = st.selectbox("Filter by Destination Branch", branch_options, key="filter_branch")

    # Apply filters
    filtered_df = filter_shipments(df, status=selected_status, branch=selected_branch)

    # --- Highlighted Shipments Table ---
    st.subheader(f"📋 Shipments ({len(filtered_df)} of {len(df)})")

    def style_status(val):
        """Return CSS class for status highlighting."""
        colors = {
            "Missing": "background-color: #ff4444; color: white;",
            "Delayed": "background-color: #ff8800; color: white;",
            "In Transit": "background-color: #0088ff; color: white;",
            "Delivered": "background-color: #00aa44; color: white;",
        }
        return colors.get(val, "")

    # Select display columns
    display_cols = ["id", "supplier", "from", "to", "current_location", "due_date", "status", "last_updated"]
    styled_df = filtered_df[display_cols].style.map(style_status, subset=["status"])
    st.dataframe(styled_df, use_container_width=True, hide_index=True)

    st.divider()

    # --- Visualizations (2 columns) ---
    viz_col1, viz_col2 = st.columns(2)

    # LEFT: Interactive Plotly Map
    with viz_col1:
        st.subheader("🗺️ Live Shipment Map")
        map_df = get_shipment_map_data(filtered_df)

        if not map_df.empty:
            # Color map matching table
            color_map = {
                "Missing": "#ff4444",
                "Delayed": "#ff8800",
                "In Transit": "#0088ff",
                "Delivered": "#00aa44",
            }

            fig_map = px.scatter_map(
                map_df,
                lat="lat",
                lon="lon",
                color="status",
                color_discrete_map=color_map,
                hover_name="id",
                hover_data={
                    "supplier": True,
                    "to": True,
                    "current_location": True,
                    "status": True,
                    "lat": False,
                    "lon": False,
                },
                zoom=5,
                center={"lat": 41.4, "lon": -75.6},  # Centered on Scranton
                height=450,
            )
            fig_map.update_layout(
                mapbox_style="open-street-map",
                margin={"r": 0, "t": 0, "l": 0, "b": 0},
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
            )
            st.plotly_chart(fig_map, use_container_width=True)
        else:
            st.info("No shipments to display on map")

    # RIGHT: Plotly Bar Chart
    with viz_col2:
        st.subheader("📈 Shipments by Status")
        if not filtered_df.empty:
            status_counts = filtered_df["status"].value_counts().reset_index()
            status_counts.columns = ["status", "count"]

            fig_bar = px.bar(
                status_counts,
                x="status",
                y="count",
                color="status",
                color_discrete_map=color_map,
                text="count",
                height=450,
            )
            fig_bar.update_layout(
                showlegend=False,
                xaxis_title="Status",
                yaxis_title="Count",
                margin={"r": 20, "t": 20, "l": 40, "b": 40},
            )
            fig_bar.update_traces(textposition="outside")
            st.plotly_chart(fig_bar, use_container_width=True)
        else:
            st.info("No data to chart")

    st.divider()

    # --- Live Event Timeline ---
    st.subheader("🕐 Live Event Timeline")
    hist_col1, hist_col2 = st.columns([3, 1])
    with hist_col2:
        # Dropdown to filter history by shipment_id
        all_shipment_ids = ["All"] + sorted(df["id"].unique().tolist())
        history_filter = st.selectbox("Filter History by Shipment", all_shipment_ids, key="history_filter")

    history_df = get_shipment_history(None if history_filter == "All" else history_filter)
    if not history_df.empty:
        # Format timestamp for display
        display_history = history_df.copy()
        st.dataframe(display_history, use_container_width=True, hide_index=True)
    else:
        st.info("No events recorded yet")


# ============================================================
# TAB 2 — Inventory (CP 2) — Placeholder
# ============================================================
with tab2:
    st.info("📦 **Inventory Management — Coming in Checkpoint 2**")
    st.markdown(
        """
        This tab will include:
        - Warehouse inventory levels by branch
        - Low-stock alerts and reorder points
        - Inventory turnover metrics
        - Integration with shipment arrivals/departures
        """
    )

# ============================================================
# TAB 3 — Suppliers (CP 3) — Placeholder
# ============================================================
with tab3:
    st.info("🤝 **Supplier Management — Coming in Checkpoint 3**")
    st.markdown(
        """
        This tab will include:
        - Supplier performance scorecards (on-time rate, defect rate)
        - Contract management and renewal tracking
        - Risk assessment (single-source, geographic concentration)
        - Supplier collaboration portal
        """
    )

# ============================================================
# TAB 4 — AI Agent (CP 4) — Placeholder
# ============================================================
with tab4:
    st.info("🤖 **AI Supply Chain Agent — Coming in Checkpoint 4**")
    st.markdown(
        """
        This tab will include:
        - Natural language queries ("Why is SHP-102 delayed?")
        - Predictive delay risk scoring
        - Automated rerouting suggestions
        - What-if scenario planning
        """
    )

# ============================================================
# Footer
# ============================================================
st.divider()
st.caption("Built for Dunder Mifflin · Powered by Streamlit, Pandas & Plotly · Checkpoint 1 Complete")