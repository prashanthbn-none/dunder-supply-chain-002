"""Operational views. Only explicit user actions call backend write functions."""

import re
from datetime import date, timedelta
from html import escape

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from backend import db
from backend import inventory as inv
from backend import shipments as ship
from ui import charts
from ui.components import (
    RISK,
    STATUS,
    badge,
    card,
    done,
    navigate,
    search,
    select,
    table,
)


def shipment_target(status="All", sid=None):
    filters = dict(ship_status=status, ship_branch="All", ship_query="")
    if sid:
        filters["ship_id"] = sid
    return "Shipment Tracker", filters


def inventory_target(risk="All", row=None, restock=False):
    prefix = "buy" if restock else "stock"
    params = {
        prefix + "_risk": risk,
        prefix + "_branch": "All",
        prefix + "_query": "",
        prefix + "_category": "All",
    }
    if row is not None:
        params.update(
            {
                prefix + "_branch": row.branch,
                prefix + "_query": row.sku,
                prefix + "_item": (row.branch, row.sku),
            }
        )
    return ("Restock Management" if restock else "Inventory Predictor"), params


def overview(ships, stock):
    sk = ship.get_shipment_kpis(ships)
    ik = inv.get_inventory_kpis(stock)
    n = sk["total"]
    total = ik["total_skus"]
    transit = int(ships.status.eq("In Transit").sum())
    delivered = int(ships.status.eq("Delivered").sum())
    units = int(stock.recommended_reorder_qty.sum())
    critical = ik["critical_count"]
    stats = [
        (
            "Total shipments",
            n,
            f"{ships.supplier.nunique()} suppliers",
            "#4338CA",
            "package_2",
            1 if n else 0,
            shipment_target(),
            "All recorded shipments",
        ),
        (
            "In transit",
            transit,
            "Currently moving",
            STATUS["In Transit"],
            "local_shipping",
            transit / max(n, 1),
            shipment_target("In Transit"),
            "Shipments marked In Transit",
        ),
        (
            "Delivered",
            delivered,
            "Completed shipments",
            STATUS["Delivered"],
            "task_alt",
            delivered / max(n, 1),
            shipment_target("Delivered"),
            "Share of all shipments delivered",
        ),
        (
            "Delayed",
            sk["delayed"],
            "Schedule exceptions",
            STATUS["Delayed"],
            "schedule",
            sk["delayed"] / max(n, 1),
            shipment_target("Delayed"),
            "Shipments marked Delayed",
        ),
        (
            "Missing shipments",
            sk["missing"],
            "Requires investigation",
            STATUS["Missing"],
            "location_off",
            sk["missing"] / max(n, 1),
            shipment_target("Missing"),
            "Shipments marked Missing",
        ),
        (
            "Critical inventory",
            critical,
            f"Of {total} branch items",
            RISK["Critical"],
            "warning",
            critical / max(total, 1),
            inventory_target("Critical"),
            "Stock cover at or below lead time",
        ),
        (
            "Reorder quantity",
            f"{units:,}",
            f"{(stock.recommended_reorder_qty > 0).sum()} items to replenish",
            "#0E7490",
            "inventory",
            None,
            inventory_target(restock=True),
            "Sum of recommended units",
        ),
        (
            "Estimated restock cost",
            f"${ik['total_reorder_value']:,.2f}",
            "At recorded unit costs",
            "#4338CA",
            "payments",
            None,
            inventory_target(restock=True),
            "Recommended quantity × unit cost",
        ),
    ]
    for offset in (0, 4):
        for col, args in zip(st.columns(4), stats[offset : offset + 4]):
            with col:
                card(*args)
    a, b = st.columns([2, 3])
    with a, st.container(border=True, width="stretch", key="panel_mix"):
        st.subheader("Shipment status")
        charts.distribution(ships)
    with b, st.container(border=True, width="stretch", key="panel_risk"):
        st.subheader("Inventory risk by branch")
        charts.branch_risk(stock)
    st.subheader("Needs attention")
    alert_list(ships, stock, preview=True)


def shipment_filters(ships, prefix):
    a, b, c = st.columns([2, 1, 1])
    query = a.text_input("Shipment ID or supplier", key=prefix + "_query", icon=":material/search:").strip()
    with b:
        status = select("Status", ["All", *STATUS], prefix + "_status")
    with c:
        branch = select("Destination", ["All", *sorted(ships["to"].unique())], prefix + "_branch")
    rows = ship.filter_shipments(ships, status=status, branch=branch)
    return rows[
        rows.id.str.contains(query, case=False, regex=False)
        | rows.supplier.str.contains(query, case=False, regex=False)
    ]


def dispatch():
    with st.expander("Dispatch new shipment", icon=":material/add_box:"):
        with st.form("dispatch", clear_on_submit=True):
            a, b = st.columns(2)
            supplier = a.text_input("Supplier").strip()
            origin = a.text_input("Origin").strip()
            destination = b.text_input("Destination branch").strip()
            due = b.date_input("Due date", value=date.today() + timedelta(days=7), min_value=date.today())
            if st.form_submit_button("Dispatch shipment", width="content", type="primary"):
                if not all((supplier, origin, destination)):
                    st.warning("Enter supplier, origin and destination.")
                else:
                    sid = ship.add_shipment(
                        supplier=supplier, origin=origin, destination=destination, due_date=due.isoformat()
                    )
                    st.session_state.notice = f"Dispatched {sid}"
                    page, params = shipment_target(sid=sid)
                    navigate(page, **params)


def tracker(ships, stock):
    dispatch()
    rows = shipment_filters(ships, "ship")
    if rows.empty:
        st.info("No matching shipments. Try another ID or clear the filters.")
        return
    st.html(" ".join(badge(s) for s in STATUS))
    charts.shipment_map(rows)
    st.subheader("Shipment ledger")
    clicked = table(rows.drop(columns="needs_attention"), "shipments", True)
    if clicked is not None:
        st.session_state.ship_id = clicked.id
    sid = select("Inspect shipment", rows.id.tolist(), "ship_id")
    row = rows[rows.id == sid].iloc[0]
    a, b = st.columns([3, 2])
    with a, st.container(border=True, width="stretch"):
        st.subheader(f"{row['from']} → {row['to']}")
        st.html(badge(row.status))
        st.text(f"{row.supplier} · Due {row.due_date}")
        st.caption(f"Last checkpoint · {row.current_location} · {row.last_updated}")
        if row.needs_attention:
            st.warning(
                "Investigate the last recorded checkpoint."
                if row.status == "Missing"
                else "Confirm a revised delivery date with the supplier."
            )
        with st.form("status_" + sid):
            status = st.selectbox("New status", list(STATUS), index=list(STATUS).index(row.status))
            loc = st.text_input("New location (optional)").strip()
            if st.form_submit_button("Update status", type="primary", width="content"):
                if status == row.status and (not loc or loc == row.current_location):
                    st.info("Choose a different status or location.")
                elif ship.update_shipment_status(
                    shipment_id=sid, new_status=status, new_location=loc or None
                ):
                    done(f"{sid} updated · {status}")
                else:
                    st.error("Shipment no longer exists.")
    with b, st.container(border=True, width="stretch"):
        st.subheader("Journey timeline")
        history = ship.get_shipment_history(shipment_id=sid)
        for e in history.itertuples():
            st.html(
                f'<div class="event">{badge(e.status)} · {escape(e.location)}<br><small>{escape(e.timestamp)}</small><br>{escape(e.note)}</div>'
            )
        if history.empty:
            st.caption("No checkpoint events yet.")


def inventory_filters(stock, prefix, apply_risk=True):
    a, b, c, d = st.columns([2, 1, 1, 1])
    query = a.text_input("SKU, item or category", key=prefix + "_query", icon=":material/search:").strip()
    with b:
        branch = select("Branch", ["All", *sorted(stock.branch.unique())], prefix + "_branch")
    with c:
        category = select("Category", ["All", *sorted(stock.category.unique())], prefix + "_category")
    with d:
        risk = select("Risk", ["All", *RISK], prefix + "_risk")
    rows = inv.filter_inventory(
        stock, risk_level=risk if apply_risk else None, branch=branch, search=re.escape(query)
    )
    return rows if category == "All" else rows[rows.category == category]


def item_selector(rows, key, clicked=None):
    options = list(zip(rows.branch, rows.sku))
    if clicked is not None:
        st.session_state[key] = (clicked.branch, clicked.sku)
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0]
    branch, sku = st.selectbox("Branch & SKU", options, format_func=lambda k: " · ".join(k), key=key)
    return rows[(rows.branch == branch) & (rows.sku == sku)].iloc[0]


def predictor(ships, stock):
    scope = inventory_filters(stock, "stock", apply_risk=False)
    rows = inv.filter_inventory(scope, risk_level=st.session_state.stock_risk)
    for col, (risk, color), icon in zip(
        st.columns(3), RISK.items(), ["priority_high", "schedule", "check_circle"]
    ):
        with col:
            count = int(scope.risk_level.eq(risk).sum())
            card(
                risk,
                count,
                f"Of {len(scope)} branch items",
                color,
                icon,
                count / max(1, len(scope)),
                ("Inventory Predictor", dict(stock_risk=risk)),
                help="Filter by risk",
            )
    if rows.empty:
        st.info("No items match the current filters.")
        return
    a, b = st.columns(2)
    with a:
        st.subheader("Stock risk · branch × SKU")
        charts.inventory_heat(rows)
    with b:
        st.subheader("Available and incoming units")
        charts.availability(rows)
    st.subheader("Inventory ledger")
    clicked = table(rows, "inventory", True)
    row = item_selector(rows, "stock_item", clicked)
    branch, sku = row.branch, row.sku
    with st.container(border=True, width="stretch"):
        st.subheader(f"{row.item_name} · 21-day forecast")
        st.html(badge(row.risk_level))
        st.caption(
            f"{branch} · {row.stock_on_hand} on hand · {row.reliable_incoming} reliable incoming · {row.burn_rate:.2f} units/day · Forecast stockout {row.projected_shortage_date}"
        )
        if row.shortage_reason:
            st.write(row.shortage_reason)
        series = inv.get_stock_projection(branch=branch, sku=sku, horizon_days=21)
        a, b = st.columns(2)
        qty = a.number_input(
            "Hypothetical reorder units",
            0,
            value=int(row.recommended_reorder_qty),
            key=f"what_{branch}_{sku}",
        )
        arrival = b.date_input(
            "Hypothetical arrival",
            value=date.today() + timedelta(days=min(21, int(row.lead_time_days))),
            min_value=date.today(),
            max_value=date.today() + timedelta(days=21),
            key=f"arrival_{branch}_{sku}",
        )
        charts.projection(series, row.safety_stock, qty, (arrival - date.today()).days)
        st.caption(
            f"Scenario only · ${qty * row.unit_cost:,.2f}. The baseline uses on-hand stock without scheduled receipts. The risk estimate also considers reliable incoming units. Negative projections indicate unmet demand."
        )
        if st.button("Review restock", width="content", icon=":material/shopping_cart:"):
            page, params = inventory_target(row=row, restock=True)
            navigate(page, **params)
    with st.expander("Adjust stock", icon=":material/edit:"):
        with st.form(f"adjust_{branch}_{sku}", clear_on_submit=True):
            delta = st.number_input("Change in units", min_value=-int(row.stock_on_hand), value=0)
            reason = st.text_input("Adjustment reason").strip()
            if st.form_submit_button("Apply adjustment", width="content"):
                if not delta or not reason:
                    st.warning("Enter a non-zero change and reason.")
                elif inv.adjust_stock(branch=branch, sku=sku, delta=delta, reason=reason):
                    done(f"{branch} · {sku} changed by {delta:+d}")
                else:
                    st.error("Stock adjustment declined.")
    adjustments(rows)


def adjustments(rows):
    st.subheader("Stock adjustments")
    changes = inv.get_stock_adjustments().merge(rows[["branch", "sku"]], on=["branch", "sku"])
    changes = search(changes, "adjust_search", "Search adjustment history")
    if not changes.empty:
        fig = go.Figure(
            go.Bar(
                x=changes.timestamp.tolist(),
                y=changes.delta.tolist(),
                text=(changes.branch + " · " + changes.sku + " · " + changes.reason).tolist(),
                marker_color=["#047857" if n > 0 else "#B91C1C" for n in changes.delta],
                hovertemplate="%{text}<br>%{x} · %{y:+d} units<extra></extra>",
            )
        )
        fig.update_xaxes(type="category")
        charts.show(fig, 230)
    table(changes, "adjustments")


def restock(ships, stock):
    rows = inventory_filters(stock, "buy")
    if rows.empty:
        st.info("No items match the current filters.")
        return
    recs = inv.get_restock_recommendations(rows)
    st.subheader("Restock recommendations")
    st.caption(
        "Critical and warning items with a positive reorder quantity. Costs use the current unit price."
    )
    clicked = None
    if not recs.empty:
        a, b, c = st.columns(3)
        a.metric("Recommended items", len(recs), border=True)
        b.metric("Units required", f"{recs.recommended_reorder_qty.sum():,}", border=True)
        c.metric("Estimated cost", f"${recs.estimated_cost.sum():,.2f}", border=True)
        st.caption("Highest estimated costs · up to 12 items")
        charts.priorities(recs)
        clicked = table(recs, "recommendations", True)
    else:
        st.success("No urgent restock recommendations for this selection.")
    rows = rows.sort_values(["risk_level", "recommended_reorder_qty"], ascending=[True, False])
    if clicked is None and "buy_item" not in st.session_state and not recs.empty:
        clicked = recs.iloc[0]
    with st.container(border=True, width="stretch"):
        st.subheader("Create restock shipment")
        row = item_selector(rows, "buy_item", clicked)
        st.html(badge(row.risk_level))
        st.text(f"{row.item_name} · {row.primary_supplier} · ${row.unit_cost:.2f} per unit")
        st.caption(
            f"{row.recommended_reorder_qty} units recommended · {row.reliable_incoming} reliable incoming · Due in 7 days"
        )
        qty = st.number_input(
            "Shipment quantity",
            min_value=1,
            value=max(1, int(row.recommended_reorder_qty)),
            key=f"qty_{row.branch}_{row.sku}_{row.recommended_reorder_qty}",
        )
        st.metric("Order estimate", f"${qty * row.unit_cost:,.2f}")
        if st.button("Create restock shipment", type="primary", width="content"):
            sid = inv.create_restock_shipment(
                branch=row.branch, sku=row.sku, qty=qty, supplier=row.primary_supplier
            )
            st.session_state.notice = f"{sid} created for {row.branch} · {qty} units"
            page, params = shipment_target(sid=sid)
            navigate(page, **params)
    st.subheader("Shipment manifest")
    manifest = inv.load_shipment_manifest().merge(rows[["branch", "sku"]], on=["branch", "sku"])
    table(search(manifest, "manifest_query"), "manifest")
    receipts()


def receipts():
    st.caption(
        "Receive all delivered manifest lines across all branches. Already received lines are skipped."
    )
    if st.button("Receive delivered stock", icon=":material/move_to_inbox:", width="content"):
        processed = inv.sync_delivered_shipments()
        done(f"{processed} manifest lines received")


def alert_list(ships, stock, preview=False):
    alerts = []
    for r in ships[ships.needs_attention].itertuples():
        alerts.append(
            (
                0 if r.status == "Missing" else 2,
                r.status,
                r.id,
                f"{r.supplier} · {r.current_location}",
                shipment_target(sid=r.id),
            )
        )
    for r in stock.itertuples():
        item = f"{r.branch} · {r.sku}"
        if r.risk_level != "Healthy":
            alerts.append(
                (
                    1 if r.risk_level == "Critical" else 3,
                    r.risk_level,
                    item,
                    r.shortage_reason,
                    inventory_target(row=r),
                )
            )
        for incoming in r.risky_shipments:
            sid = incoming["shipment_id"]
            alerts.append(
                (
                    1 if incoming["status"] == "Missing" else 2,
                    "Risky incoming",
                    sid,
                    f"{item} · {incoming['quantity']} units · {incoming['status']}",
                    shipment_target(sid=sid),
                )
            )
    for r in inv.get_restock_recommendations(stock).itertuples():
        alerts.append(
            (
                1 if r.risk_level == "Critical" else 3,
                "Restock",
                f"{r.branch} · {r.sku}",
                f"{r.risk_level} · {r.recommended_reorder_qty} units · ${r.estimated_cost:,.2f}",
                inventory_target(row=r, restock=True),
            )
        )
    alerts.sort(key=lambda a: a[0])
    if preview:
        alerts = alerts[:4]
    else:
        a, b = st.columns([1, 2])
        with a:
            kind = select(
                "Alert type",
                ["All", "Missing", "Critical", "Delayed", "Warning", "Risky incoming", "Restock"],
                "kind",
            )
        term = b.text_input("Search alerts", icon=":material/search:").strip().casefold()
        alerts = [
            a for a in alerts if (kind == "All" or a[1] == kind) and term in " ".join(a[1:4]).casefold()
        ]
        st.caption(f"{len(alerts)} matching alerts · Highest priority first")
        if alerts:
            report = pd.DataFrame([a[1:4] for a in alerts], columns=["type", "record", "detail"])
            st.download_button(
                "Download alerts",
                report.to_csv(index=False),
                "alerts.csv",
                "text/csv",
                width="content",
                on_click="ignore",
            )
    if not alerts:
        st.info("No matching alerts.")
    for i, (_, kind, title, detail, (page, params)) in enumerate(alerts):
        with st.container(border=True, width="stretch"):
            a, b, c = st.columns([1, 3, 1], vertical_alignment="center")
            a.html(badge(kind))
            b.text(title)
            b.caption(detail)
            if c.button("Open record", key=f"alert_{kind}_{title}_{i}", width="stretch"):
                navigate(page, **params)


def reports(ships, stock):
    section = st.segmented_control(
        "Report", ["Shipments", "Inventory", "Usage history"], default="Shipments", selection_mode="single"
    )
    if section == "Shipments":
        rows = shipment_filters(ships, "report")
        if not rows.empty:
            a, b = st.columns(2)
            with a:
                st.subheader("Delivered share")
                charts.gauge(rows)
            with b:
                st.subheader("Shipment flow · count")
                charts.flow(rows)
            table(rows, "shipment_report")
            history = ship.get_shipment_history()
            st.subheader("Event log")
            table(search(history[history.shipment_id.isin(rows.id)], "event_search"), "shipment_events")
        else:
            st.info("No matching shipments.")
    else:
        rows = inventory_filters(stock, "report_stock")
        if rows.empty:
            st.info("No matching items.")
        elif section == "Usage history":
            usage = inv.load_usage_history().merge(rows[["branch", "sku"]], on=["branch", "sku"])
            totals = usage.groupby("date").units_used.sum()
            st.subheader("Daily units consumed")
            charts.show(
                go.Figure(
                    go.Scatter(
                        x=totals.index.tolist(),
                        y=totals.tolist(),
                        mode="lines+markers",
                        line_color=charts.INDIGO,
                        fill="tozeroy",
                    )
                )
            )
            table(usage, "usage")
        else:
            charts.branch_risk(rows)
            table(rows, "inventory_report")


def settings(ships, stock):
    st.subheader("Database activity")
    summary = db.get_database_summary()
    table(pd.DataFrame(summary.items(), columns=["table", "rows"]), "database_summary")
    with st.container(border=True, width="stretch"):
        st.subheader("Simulation controls")
        st.warning("Each simulation writes to the active SQLite database. Live refresh only reads records.")
        a, b = st.columns(2)
        if a.button("Simulate shipment event", width="stretch"):
            done(ship.simulate_live_event()["message"])
        if b.button("Simulate usage day", width="stretch"):
            result = inv.simulate_usage_day()
            done(
                f"{result['total_units_consumed']} units consumed across {result['skus_updated']} branch items"
            )
    st.subheader("Database reset")
    if st.session_state.demo:
        with st.form("reset_demo", clear_on_submit=True, enter_to_submit=False):
            confirm = st.text_input("Type RESET to replace the temporary demo records with seed data")
            if st.form_submit_button("Reset demo database", width="content"):
                if confirm == "RESET":
                    db.reset_database()
                    done("Temporary demo database reset")
                else:
                    st.warning("Confirmation did not match.")
    else:
        st.caption(
            "Reset is disabled for the working database. Start a separate demo process with DUNDER_DEMO=1 to use a temporary copy."
        )


VIEWS = {
    "Overview": overview,
    "Shipment Tracker": tracker,
    "Inventory Predictor": predictor,
    "Restock Management": restock,
    "Alerts & Exceptions": alert_list,
    "Analytics & Reports": reports,
    "Settings": settings,
}
