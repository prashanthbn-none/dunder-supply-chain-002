"""Supplier readiness and current platform health."""

import streamlit as st

import ui_components as ui


@st.fragment(run_every="5s")
def hub():
    ui.render_top_utility_bar()
    readiness, health = st.columns(2, gap="medium")
    with readiness, ui.card("supplier", True):
        st.html(ui.status_pill("Checkpoint 3 · PLANNED"))
        ui.title("Supplier reliability & dual-sourcing")
        st.write("Supplier scoring and failover are planned for the next backend release.")
        st.divider()
        st.markdown("**Supplier health index**")
        st.write("Assess on-time, in-full deliveries, defect rates and lead-time volatility on a 0–100 scale.")
        st.markdown("**Backup sourcing**")
        st.write("Compare alternative suppliers before reassigning an at-risk order.")
    with health, ui.card("readiness", True):
        ui.governance()


hub()
