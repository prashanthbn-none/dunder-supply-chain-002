"""Scope 3 operating estimates, scenario comparison and audit evidence."""

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import ui_components as ui
from backend import carbon


def optimizer(rfi):
    ui.title("Pareto mode comparison")
    preset = (
        st.pills("Presets", ["Eco-First", "Balanced", "Crisis"], default="Balanced", key="preset")
        or "Balanced"
    )
    a, b = st.columns(2)
    qty = a.number_input("Order units", 1, 1000000, 1000, step=50)
    km = b.number_input("Distance (km)", 1.0, 30000.0, 200.0)
    rows = carbon.optimize_pareto_modes(units=qty, distance_km=km, preset=preset, include_aviation_rfi=rfi)
    for r in rows:
        if r["is_winner"]:
            st.html(ui.badge(f"Best fit · {r['mode']}", ui.TEAL))
    if rows:
        ui.comparison(
            ["Mode", "Cost", "Hours", "kg CO₂e", "Score"],
            [
                (
                    r["is_winner"],
                    [
                        r["mode"],
                        f"${r['cost_usd']:,.2f}",
                        f"{r['lead_time_hours']:.1f}",
                        f"{r['co2e_kg']:,.2f}",
                        f"{r['normalized_score']:.4f}",
                    ],
                )
                for r in rows
            ],
        )
        ui.title("Freight cost vs. lead time")
        fig = go.Figure()
        peak = max(r["co2e_kg"] for r in rows) or 1
        for r in rows:
            fig.add_scatter(
                x=[r["lead_time_hours"]],
                y=[r["cost_usd"]],
                mode="markers",
                name=r["mode"],
                marker=dict(
                    size=12 + 25 * (r["co2e_kg"] / peak) ** 0.5,
                    color=ui.GREEN if r["is_winner"] else ui.BLUE,
                    line=dict(width=1, color="white"),
                ),
                hovertemplate=r["mode"]
                + "<br>%{x:.1f} h · $%{y:,.2f}<br>"
                + f"{r['co2e_kg']:.2f} kg CO₂e<extra></extra>",
            )
        fig.update_layout(
            height=290,
            xaxis_title="Lead time (hours)",
            xaxis_range=[0, max(r["lead_time_hours"] for r in rows) * 1.15],
            yaxis_title="Cost (USD)",
            legend=dict(orientation="h", y=-0.35),
        )
        ui.plot(fig)
        st.caption("Marker area reflects emissions. Green marks the lowest weighted score.")


@st.fragment(run_every="5s")
def sustainability():
    ui.render_top_utility_bar()
    with ui.card("scope"):
        rfi = st.toggle(
            "1.9x Aviation RFI",
            key="include_aviation_rfi",
            on_change=ui.remember,
            args=("include_aviation_rfi",),
            help="Apply the 1.9× radiative forcing index to air freight, including charts and exports.",
        )
        metrics = carbon.get_sdg_dashboard_metrics(include_aviation_rfi=rfi)
        with st.container(horizontal=True, width="stretch"):
            for fmt in ("csv", "json"):
                content, name = carbon.export_scope3_audit_bundle(fmt=fmt, include_aviation_rfi=rfi)
                st.download_button(
                    "Scope 3 audit · " + fmt.upper(),
                    content,
                    name,
                    "text/csv" if fmt == "csv" else "application/json",
                    icon=":material/download:",
                    on_click="ignore",
                    width="content",
                )
    nine, twelve, thirteen = metrics["sdg_9"], metrics["sdg_12"], metrics["sdg_13"]
    budget = thirteen["13_2_2_co2e_budget_utilization_pct"]
    ui.metrics(
        [
            (
                "Fleet Scope 3",
                f"{thirteen['13_1_total_co2e_kg']:,.2f} kg",
                f"{thirteen['13_1_annualized_co2e_kg']:,.0f} kg annualized",
                ui.TEAL,
            ),
            ("Carbon intensity", f"{nine['9_4_1_kg_co2e_per_usd']:.5f}", "kg CO₂e / $ inventory", ui.BLUE),
            (
                "Overstock",
                f"{twelve['12_2_overstock_ratio_pct']:.1f}%",
                f"${twelve['12_5_theft_and_shrinkage_flagged_usd']:,.2f} flagged",
                ui.AMBER,
            ),
            (
                "Carbon budget",
                f"{budget:.1f}%",
                f"{thirteen['13_1_lead_time_volatility_buffer_units']:,} buffer units",
                ui.GREEN,
            ),
        ]
    )
    st.progress(ui.pct(budget / 100), text="Carbon budget used")
    a, b = st.columns([45, 55])
    with a, ui.card("modal", True):
        ui.title("Freight modal split")
        modes = nine["9_1_2_modal_split"]
        names = list(modes)
        values = [r["co2e_kg"] for r in modes.values()]
        volumes = [r["tonne_km"] for r in modes.values()]
        fig = go.Figure(
            go.Pie(
                labels=names,
                values=values,
                customdata=[[r["tonne_km"], r["pct"]] for r in modes.values()],
                hole=0.72,
                sort=False,
                marker=dict(
                    colors=[ui.TEAL, ui.BLUE, ui.AMBER, "#64748B"], line=dict(color="white", width=2)
                ),
                textinfo="none",
                hovertemplate="%{label}<br>%{customdata[0]:,.1f} t-km · %{customdata[1]:.1f}% activity<br>%{value:.2f} kg · %{percent:.1%} emissions<extra></extra>",
            )
        )
        fig.update_layout(
            height=360,
            margin=dict(t=8, b=8, l=8, r=8),
            legend=dict(orientation="h", x=0.5, xanchor="center", y=-0.04),
            annotations=[
                dict(
                    text=f"<b>{sum(values):,.1f}</b><br>kg CO₂e",
                    x=0.5,
                    y=0.5,
                    showarrow=False,
                    font=dict(size=17),
                )
            ],
        )
        ui.plot(fig)
        ui.table(
            pd.DataFrame(
                {
                    "mode": names,
                    "CO₂e (kg)": values,
                    "tonne-km": volumes,
                    "share (%)": [r["pct"] for r in modes.values()],
                }
            )
        )
    with b, ui.card("pareto", True):
        optimizer(rfi)
    left, right = st.columns([6.5, 3.5])
    with left, ui.card("trace"):
        ui.title("UN SDG traceability matrix")
        st.caption("SQL-derived operational indicators · " + metrics["computed_at"])
        ui.table(
            pd.DataFrame(
                [
                    ("9", "9.1.2", "Freight activity (t-km)", f"{sum(volumes):,.2f}"),
                    ("9", "9.4.1", "CO₂e per USD", f"{nine['9_4_1_kg_co2e_per_usd']:.6f} kg"),
                    ("9", "9.4.1", "Inventory value", f"${nine['total_inventory_value_usd']:,.2f}"),
                    ("12", "12.2", "Overstock", f"{twelve['12_2_overstock_ratio_pct']:.2f}%"),
                    (
                        "12",
                        "12.5",
                        "Theft and shrinkage flagged",
                        f"${twelve['12_5_theft_and_shrinkage_flagged_usd']:,.2f}",
                    ),
                    ("12", "12.6", "Audit events", str(twelve["12_6_audit_events_logged"])),
                    ("13", "13.1", "Total CO₂e", f"{thirteen['13_1_total_co2e_kg']:,.2f} kg"),
                    ("13", "13.1", "Annualized CO₂e", f"{thirteen['13_1_annualized_co2e_kg']:,.2f} kg"),
                    (
                        "13",
                        "13.1",
                        "Lead-time volatility buffer",
                        f"{thirteen['13_1_lead_time_volatility_buffer_units']:,} units",
                    ),
                    ("13", "13.2.2", "Carbon budget utilization", f"{budget:.2f}%"),
                ],
                columns=["SDG", "Indicator", "Operational measure", "Value"],
            )
        )

    with right, ui.card("governance"):
        ui.governance()


sustainability()
