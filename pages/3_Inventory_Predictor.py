"""Automatic purchasing, forecasting and branch balancing."""

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import ui_components as ui
from backend import inventory as inv


def policy_bar():
    with st.expander("Replenishment Policy Settings", expanded=False):
        p = inv.get_replenishment_policy()
        with st.form("policy_settings", border=False):
            a, b = st.columns(2)
            enabled = a.toggle("Auto-Replenish (s, Q)", bool(p["auto_replenish_enabled"]), key="auto")
            pool = b.toggle(
                "Consolidate Cross-Branch Bulk POs", bool(p["consolidate_bulk_orders"]), key="pool"
            )
            c, d = st.columns(2, vertical_alignment="center")
            prefer = c.toggle(
                "Prefer Inter-Branch Rebalancing", bool(p["prefer_interbranch_rebalance"]), key="prefer"
            )
            cap = d.number_input(
                "Auto-Approve Spend Cap ($ USD)",
                min_value=0.0,
                value=float(p["auto_approve_limit_usd"]),
                step=100.0,
                key="cap",
            )
            if st.form_submit_button("Save Policy", type="primary", width="content"):
                inv.update_replenishment_policy(
                    auto_replenish_enabled=int(enabled),
                    consolidate_bulk_orders=int(pool),
                    prefer_interbranch_rebalance=int(prefer),
                    auto_approve_limit_usd=cap,
                )
                st.toast("Replenishment policy saved")


def allocations_text(allocations):
    return " · ".join(f"{branch}: {units:,}" for branch, units in sorted(allocations.items())) or "—"


def overview(pending):
    forecast = inv.predict_inventory_shortages()
    k = inv.get_inventory_kpis(forecast_df=forecast)
    value = (forecast.stock_on_hand * forecast.unit_cost).sum()
    risk = forecast.loc[forecast.risk_level.isin(["Critical", "Warning"]), "recommended_reorder_qty"].sum()
    ui.metrics(
        [
            ("Critical SKUs", k["critical_count"], "Branch / SKU pairs", ui.RED),
            ("High-risk SKUs", k["warning_count"], "Warning category", ui.AMBER),
            ("Pending bulk POs", len(pending), "Awaiting authorization", ui.BLUE),
            ("Inventory value", f"${value:,.2f}", f"{risk:,} units to reorder at risk", ui.GREEN),
        ]
    )


def approvals(pending):
    with ui.card("approvals"):
        ui.title("Pending bulk PO approvals")
        if not pending:
            st.caption("No orders awaiting approval.")
        for o in pending:
            pid = o["po_id"]
            details, action = st.columns([2, 1], vertical_alignment="center")
            details.text(
                f"{pid} · {o['sku']} · {o['total_units']:,} units / {o['pallets']} pallets · "
                f"${o['unit_price_usd']:,.2f} each · ${o['total_cost_usd']:,.2f}"
            )
            details.caption(f"{o['transport_mode']} · {allocations_text(o['allocations'])}")
            if action.button("Approve & dispatch", key="approve_" + pid, width="stretch", type="primary"):
                ui.action(inv.approve_bulk_order(po_id=pid), "Order dispatched")
        with st.expander("Active & dispatched bulk PO ledger"):
            orders = [
                {k: v for k, v in o.items() if k != "allocations_json"}
                for o in inv.get_bulk_orders()
                if o["status"] != "PENDING_APPROVAL"
            ]
            for order in orders:
                order["allocations"] = allocations_text(order["allocations"])
            ui.table(pd.DataFrame(orders))


def chart(*, sku, branch):
    data = inv.get_sawtooth_series(sku=sku, branch=branch, horizon_days=21)
    rows = data["series"]
    if not rows:
        st.info("No forecast returned.")
        return
    window = data["lead_time_window"]
    x = [r["day"] for r in rows]
    y = [r["stock"] for r in rows]
    fig = go.Figure(
        go.Scatter(
            x=x,
            y=y,
            name="Stock",
            mode="lines",
            line_shape="hv",
            text=[f"{r['date']} · {r['event'] or ''}" for r in rows],
            line=dict(width=3, color=ui.BLUE),
            hovertemplate="%{text}<br>%{y:,.1f} units<extra></extra>",
        )
    )
    fig.add_hrect(
        y0=0, y1=data["safety_stock"], fillcolor="#CCFBF1", opacity=0.6, line_width=0, layer="below"
    )
    fig.add_hrect(
        y0=data["safety_stock"], y1=data["rop"], fillcolor=ui.AMBER, opacity=0.06, line_width=0, layer="below"
    )
    fig.add_hline(
        y=data["safety_stock"],
        line_color=ui.GREEN,
        annotation_text="Safety stock",
        annotation_position="bottom right",
    )
    fig.add_hline(y=data["rop"], line_dash="dash", line_color=ui.AMBER, annotation_text="ROP")
    if window and window["start_day"] is not None and window["end_day"] is not None:
        fig.add_vrect(
            x0=window["start_day"],
            x1=min(max(x), window["end_day"]),
            fillcolor=ui.BLUE,
            opacity=0.10,
            line_width=0,
            layer="below",
        )
    fig.update_layout(
        height=400,
        margin=dict(t=24, l=4, r=12, b=8),
        hovermode="x unified",
        font=dict(family="Segoe UI, Arial", size=13, color="#475569"),
        xaxis=dict(nticks=6, title="Forecast day"),
        yaxis=dict(title="Units", gridcolor="#EEF2F6", rangemode="tozero"),
        plot_bgcolor="white",
    )
    ui.plot(fig)
    st.caption(
        f"Safety stock · {data['safety_stock']:,.0f}   /   ROP · {data['rop']:,.0f}   /   Blue · lead-time window"
    )


@st.fragment(run_every="5s")
def planning():
    ui.render_top_utility_bar()
    pending = inv.get_bulk_orders(status="PENDING_APPROVAL")
    overview(pending)
    policy_bar()
    forecast, orders, networks = st.tabs(
        ["Forecast & Sawtooth", "Bulk PO Approvals", "Consolidation & Rebalancing"]
    )
    with forecast:
        forecast_view()
    with orders:
        approvals(pending)
    with networks:
        networks_view()


def forecast_view():
    items = {(r.sku, r.branch): r.item_name for r in inv.load_inventory().itertuples()}
    if not items:
        st.info("No stock records.")
        return
    a, b = st.columns([65, 35])
    with a, ui.card("projection", True):
        ui.title("Inventory position")
        product, site = st.columns([2, 1])
        branches = sorted({k[1] for k in items})
        target = st.session_state.pop("stock_target", None)
        if target and (target[1], target[0]) in items:
            st.session_state.inventory_branch = target[0]
            st.session_state["sku_" + target[0]] = target[1]
        branch = site.selectbox(
            "Branch",
            branches,
            key="inventory_branch",
            index=branches.index("Scranton") if "Scranton" in branches else 0,
        )
        skus = sorted(k[0] for k in items if k[1] == branch)
        sku = product.selectbox(
            "SKU",
            skus,
            index=skus.index("DM-A4-COPY") if "DM-A4-COPY" in skus else 0,
            format_func=lambda v: f"{v} · {items[v, branch]}",
            key="sku_" + branch,
        )
        m = inv.compute_advanced_inventory_metrics(sku=sku, branch=branch)
        chart(sku=sku, branch=branch)
    with b, ui.card("variance", True):
        ui.title("Safety stock & forecast accuracy")
        ui.mini(
            [
                ("Inventory position", m["inventory_position"]),
                ("Reorder point", m["reorder_point"]),
                ("Safety stock", m["safety_stock"]),
                ("Allocated", m["allocated"]),
            ]
        )
        ui.readings(
            [
                ("On hand", m["on_hand"]),
                ("Reliable on order", m["reliable_on_order"]),
                ("WAPE", f"{m['wape']:.2%}"),
                ("CV²", m["cv2"]),
                ("Z-score", m["z_score"]),
                ("Service level", f"{m['service_level']:.1%}"),
                ("MAE (units)", m["mae"]),
                ("ADI", m["adi"]),
            ]
        )
        st.caption(
            f"Position = {m['on_hand']} + {m['reliable_on_order']} − {m['allocated']} = {m['inventory_position']}"
        )
        st.html(ui.badge("Intermittent Demand" if m["is_intermittent"] else "Smooth Demand", ui.BLUE))
        ui.title("Variance contribution")
        demand, lead = m["demand_variance_pct"], m["lead_time_variance_pct"]
        st.html(
            f'<div style="display:flex;height:12px;border-radius:6px;overflow:hidden">'
            f'<div style="width:{demand}%;background:{ui.BLUE}"></div>'
            f'<div style="width:{lead}%;background:{ui.TEAL}"></div></div>'
        )
        st.caption(f"Demand {demand:.1f}% · Lead time {lead:.1f}%")
    with ui.card("lots"):
        plan = inv.calculate_bulk_order_plan(sku=sku, branch=branch)
        ui.title("Bulk pricing · " + str(plan["primary_supplier"]))
        a, b = st.columns(2)
        with a:
            ui.readings(
                [
                    ("EOQ / MOQ", f"{plan['eoq_units']:,.0f} / {plan['moq_units']} units"),
                    (
                        "Pallet-rounded lot",
                        f"{plan['recommended_units']:,} units · {plan['pallets']} × {plan['pallet_size']}",
                    ),
                    ("Base unit price", f"${plan['base_unit_price_usd']:,.2f}"),
                    ("Projected cover", f"{plan['projected_days_of_cover']:.1f} days"),
                    (str(plan["tier_applied"]), f"${plan['unit_price_usd']:,.2f} per unit"),
                    ("Total / saved", f"${plan['total_cost_usd']:,.2f} / ${plan['tier_savings_usd']:,.2f}"),
                ]
            )
            if plan["overstock_warning"]:
                st.warning(f"Projected coverage exceeds 45 days · {plan['projected_days_of_cover']:.1f} days")
        with b:
            tiers = []
            for tier in plan["tiers"]:
                active = plan["tier_applied"].startswith(tier["tier"])
                tiers.append(
                    (
                        active,
                        [
                            tier["tier"] + (" · APPLIED" if active else ""),
                            f"{tier['min_units']:,}",
                            f"${tier['unit_price']:.2f}",
                        ],
                    )
                )
            ui.comparison(["Price tier", "Min. units", "Unit price"], tiers)


def networks_view():
    with ui.card("consolidation"):
        ui.title("Cross-branch consolidation")
        groups = inv.consolidate_bulk_orders()
        if not groups:
            st.caption("No combined lots available.")
        for i, g in enumerate(groups):
            with ui.card(f"pool_{i}"):
                st.text(f"{', '.join(g['branches'])} · {g['transport_mode']} · {g['pallets']} pallets")
                st.text(f"{g['sku']} · {g['total_units']:,} units · {g['tier_applied']}")
                st.caption(allocations_text(g["allocations"]))
                st.html(
                    ui.badge(f"${g['cost_savings_usd']:,.2f} saved", ui.GREEN)
                    + ui.badge(f"{g['co2e_saved_kg']:.2f} kg CO₂e saved", ui.GREEN)
                )
                if g["upgraded_from_ltl"]:
                    st.html(ui.badge("LTL → Truckload", ui.GREEN))
                st.caption(
                    f"LTL (218 g/t-km) {g['co2e_ltl_kg']:.2f} kg vs. truckload (93 g/t-km) {g['co2e_truckload_kg']:.2f} kg"
                )
    with ui.card("transfers"):
        ui.title("Inter-branch rebalance")
        options = inv.find_rebalance_options()
        if not options:
            st.caption("No eligible transfers available.")
            return
        choices = {}
        rows = []
        for option in options:
            src, dst = option["from_branch"], option["to_branch"]
            sku, qty = option["sku"], option["transfer_qty"]
            label = f"{sku} · {src} → {dst} · {qty:,} units"
            choices[label] = option
            rows.append({
                "sku": sku, "route": f"{src} → {dst}", "units": qty,
                "donor surplus": option["donor_surplus_available"],
                "distance (km)": round(option["distance_km"], 1),
                "estimated cost": option["estimated_cost_usd"],
                "CO₂e (kg)": round(option["co2e_kg"], 2),
                "days gained": round(option["days_cover_gained"], 1),
            })
        ui.table(pd.DataFrame(rows))
        label = st.selectbox("Transfer route and quantity", choices.keys())
        selected = choices[label]
        if st.button("Execute Selected Transfer", key="move_" + label, width="content", type="primary"):
            ui.action(
                inv.execute_interbranch_transfer(
                    sku=selected["sku"], from_branch=selected["from_branch"],
                    to_branch=selected["to_branch"], qty=selected["transfer_qty"],
                ),
                "Transfer complete",
            )


planning()
