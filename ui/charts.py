"""Plotly views over filtered shipment and forecast rows."""

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from backend import shipments as ship
from ui.components import RISK, STATUS

INDIGO = "#4F46E5"
CYAN = "#0891B2"


def show(fig, height=315):
    fig.update_layout(
        height=height,
        margin=dict(t=20, b=16, l=10, r=12),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family="Segoe UI, sans-serif", color="#334155", size=13),
        legend=dict(orientation="h", y=-0.18, x=0),
        hoverlabel=dict(bgcolor="#0F172A", font_color="white"),
    )
    fig.update_yaxes(gridcolor="#E2E8F0", automargin=True)
    fig.update_xaxes(automargin=True)
    st.plotly_chart(fig, width="stretch", theme=None, config={"displaylogo": False, "responsive": True})


def distribution(df):
    counts = df.status.value_counts().reindex(STATUS, fill_value=0)
    fig = go.Figure(
        go.Pie(
            labels=list(STATUS),
            values=counts.tolist(),
            hole=0.73,
            sort=False,
            marker=dict(colors=list(STATUS.values()), line=dict(width=3, color="white")),
            textinfo="none",
            hovertemplate="%{label} · %{value} (%{percent})<extra></extra>",
        )
    )
    fig.add_annotation(x=0.5, y=0.5, text=f"<b>{len(df)}</b><br>Shipments", showarrow=False, font_size=18)
    show(fig)


def branch_risk(df):
    counts = pd.crosstab(df.branch, df.risk_level).reindex(columns=RISK, fill_value=0)
    fig = go.Figure()
    for risk, color in RISK.items():
        fig.add_bar(
            name=risk,
            x=counts.index.tolist(),
            y=counts[risk].tolist(),
            marker_color=color,
            hovertemplate="%{x} · %{y} items<extra>" + risk + "</extra>",
        )
    fig.update_layout(barmode="stack")
    show(fig)


def shipment_map(df):
    # The backend substitutes the destination or Scranton for unknown locations.
    # Omit those records rather than representing a fallback as a known position.
    known = df[df.current_location.isin(ship.LOCATION_COORDS)]
    st.caption("Simulated location references from recorded checkpoints · No live GPS or inferred routes.")
    if len(df) > len(known):
        st.caption(f"{len(df) - len(known)} shipments without mapped checkpoints remain in the ledger.")
    if known.empty:
        return
    points = ship.get_shipment_map_data(known)
    groups = []
    for (lat, lon), g in points.groupby(["lat", "lon"]):
        priority = next(s for s in reversed(STATUS) if s in g.status.values)
        info = "<br>".join(f"{r.id} · {r.supplier} · {r.status}" for r in g.itertuples())
        groups.append(
            dict(lat=lat, lon=lon, status=priority, n=len(g), info=info, location=g.current_location.iloc[0])
        )
    fig = go.Figure()
    modern = hasattr(go, "Scattermap")
    trace = go.Scattermap if modern else go.Scattermapbox
    for status, color in STATUS.items():
        rows = [p for p in groups if p["status"] == status]
        if not rows:
            continue
        fig.add_trace(
            trace(
                name=status,
                lat=[p["lat"] for p in rows],
                lon=[p["lon"] for p in rows],
                mode="markers",
                marker=dict(size=[16 + 6 * np.log2(p["n"]) for p in rows], color=color, opacity=0.9),
                text=[f"<b>{p['location']} · {p['n']}</b><br>{p['info']}" for p in rows],
                hovertemplate="%{text}<extra></extra>",
            )
        )
    span = max(
        float(points.lon.max() - points.lon.min()), float(points.lat.max() - points.lat.min()) * 2, 0.5
    )
    layout = dict(
        style="carto-positron",
        center=dict(
            lat=(points.lat.min() + points.lat.max()) / 2, lon=(points.lon.min() + points.lon.max()) / 2
        ),
        zoom=max(2, min(9, np.log2(220 / span))),
    )
    fig.update_layout(**{("map" if modern else "mapbox"): layout}, showlegend=False, uirevision="checkpoints")
    show(fig, 400)
    st.caption("Larger markers group shared coordinates. Colour shows the highest priority status.")


def inventory_heat(df):
    matrix = df.assign(score=df.risk_level.map({"Healthy": 0, "Warning": 1, "Critical": 2})).pivot(
        index="branch", columns="sku", values="score"
    )
    heat = go.Figure(
        go.Heatmap(
            x=matrix.columns.tolist(),
            y=matrix.index.tolist(),
            z=matrix.values.tolist(),
            text=matrix.replace({0: "Healthy", 1: "Warning", 2: "Critical"}).values.tolist(),
            texttemplate="%{text}",
            hovertemplate="%{y} · %{x}<br>%{text}<extra></extra>",
            hoverongaps=False,
            xgap=4,
            ygap=4,
            zmin=0,
            zmax=2,
            colorscale=[[0, "#A7F3D0"], [0.5, "#FDE68A"], [1, "#FECACA"]],
            showscale=False,
        )
    )
    show(heat, 290)


def availability(df):
    totals = df.groupby("branch")[["stock_on_hand", "reliable_incoming"]].sum()
    fig = go.Figure()
    for field, name, color in [
        ("stock_on_hand", "On hand", INDIGO),
        ("reliable_incoming", "Reliable incoming", CYAN),
    ]:
        fig.add_bar(x=totals.index.tolist(), y=totals[field].tolist(), name=name, marker_color=color)
    show(fig)


def projection(series, safety, qty, arrival):
    dates = series.date.tolist()
    stock = series.projected_stock.to_numpy()
    fig = go.Figure()
    fig.add_scatter(
        x=dates,
        y=stock.tolist(),
        name="Current trajectory",
        mode="lines",
        line_color=INDIGO,
        fill="tozeroy",
        fillcolor="rgba(99,102,241,.08)",
    )
    if qty:
        scenario = stock + np.where(series.day.to_numpy() >= arrival, qty, 0)
        fig.add_scatter(
            x=dates, y=scenario.tolist(), name="Hypothetical receipt", line=dict(color="#047857", dash="dash")
        )
    fig.add_hline(y=safety, line_color="#B45309", line_dash="dot", annotation_text="Safety stock")
    depleted = np.flatnonzero(stock <= 0)
    if len(depleted):
        day = dates[depleted[0]]
        fig.add_scatter(
            x=[day], y=[0], mode="markers", name="Stockout · " + day, marker=dict(size=10, color="#B91C1C")
        )
    fig.update_layout(hovermode="x unified", yaxis_title="Units")
    show(fig, 350)


def priorities(rows):
    data = rows.nlargest(12, "estimated_cost").sort_values("estimated_cost")
    fig = go.Figure(
        go.Bar(
            x=data.estimated_cost.tolist(),
            y=(data.branch + " · " + data.sku).tolist(),
            marker_color=data.risk_level.map(RISK).tolist(),
            orientation="h",
            customdata=data.recommended_reorder_qty.tolist(),
            hovertemplate="%{y}<br>%{customdata} units · $%{x:,.2f}<extra></extra>",
        )
    )
    fig.update_xaxes(tickprefix="$")
    show(fig, max(240, 40 * len(data)))


def flow(df):
    pairs = df.groupby(["from", "to"]).size().reset_index(name="count")
    origins = pairs["from"].unique().tolist()
    destinations = pairs["to"].unique().tolist()
    fig = go.Figure(
        go.Sankey(
            node=dict(
                label=origins + destinations,
                pad=18,
                thickness=14,
                color=[INDIGO] * len(origins) + [CYAN] * len(destinations),
            ),
            link=dict(
                source=[origins.index(x) for x in pairs["from"]],
                target=[len(origins) + destinations.index(x) for x in pairs["to"]],
                value=pairs["count"].tolist(),
                color="rgba(99,102,241,.22)",
            ),
        )
    )
    show(fig)


def gauge(df):
    pct = 100 * df.status.eq("Delivered").mean()
    fig = go.Figure(
        go.Indicator(
            mode="gauge+number",
            value=pct,
            number=dict(suffix="%", valueformat=".1f"),
            gauge=dict(
                axis=dict(range=[0, 100]), bar=dict(color="#047857"), bgcolor="#E2E8F0", borderwidth=0
            ),
        )
    )
    show(fig)
