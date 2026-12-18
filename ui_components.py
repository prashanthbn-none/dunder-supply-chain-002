"""Shared controls for the Day 2 SQLite control tower."""

import time
from html import escape
from threading import Lock

import streamlit as st

from backend import cloud_sync, db, packages, telemetry

FLEET = "pages/1_Live_Fleet_Map.py"
ORDERS = "pages/2_Order_Package_Tracking.py"
INVENTORY = "pages/3_Inventory_Predictor.py"
CARBON = "pages/4_Sustainability_Carbon.py"
ROADMAP = "pages/5_Day2_Expansion.py"

RED, AMBER, GREEN, BLUE = "#B91C1C", "#B45309", "#047857", "#1D4ED8"
TEAL = GREEN
TONES = {"critical": RED, "warning": AMBER, "healthy": GREEN, "neutral": BLUE}
STATUS = {
    "Missing": RED,
    "Delayed": AMBER,
    "In Transit": BLUE,
    "Delivered": GREEN,
    "Critical": RED,
    "Warning": AMBER,
    "Healthy": GREEN,
    "High": RED,
    "Medium": AMBER,
}
PALETTE = {
    RED: ("#FEF2F2", "#FECACA"),
    AMBER: ("#FFFBEB", "#FDE68A"),
    GREEN: ("#ECFDF5", "#A7F3D0"),
    BLUE: ("#EFF6FF", "#BFDBFE"),
}
INCIDENTS = {
    "Route detour": (telemetry.simulate_detour, {}),
    "Cargo theft · 3 boxes": (packages.simulate_midroute_theft, {"missing_boxes": 3}),
    "Cargo split · 15 km": (packages.simulate_cargo_split, {"offset_km": 15.0}),
    "GPS blackout": (telemetry.simulate_gps_blackout, {}),
    "GPS spoofing": (telemetry.simulate_gps_spoofing, {}),
    "Highway stall · 45 min": (telemetry.simulate_highway_dwell, {"minutes": 45}),
}


def inject_paper_ink_css():
    st.html("""
    <style>
    :root{--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
    .stMainBlockContainer{max-width:1840px;padding:1.25rem clamp(16px,2vw,36px) 48px}
    .stMainBlockContainer:has(.st-key-utility){margin-top:3rem}
    .stMainBlockContainer [data-testid=stVerticalBlock]{gap:12px}
    .stMain h3{font-size:17px;letter-spacing:-.02em;padding:0}
    .stMain [data-testid=stCaptionContainer] p{font-size:13px;color:#475569}
    .stMain [class*="st-key-card_"],.metric,.st-key-utility{border:1px solid #E2E8F0;
        border-radius:10px;padding:16px;background:#FFFFFF;box-shadow:0 1px 2px rgba(15,23,42,.04)}
    .st-key-utility{padding:8px 14px}
    .command,.security-row{display:flex;align-items:center;gap:12px;white-space:nowrap;overflow-x:auto}
    .command>*{flex-shrink:0}
    .command .badge{white-space:nowrap}
    .command .brand{margin-right:auto;font-size:13px}
    .command .cloud{font-size:13px;color:#475569}
    .security-row{gap:0;border:1px solid #E2E8F0;border-radius:10px;background:white}
    .security-row div{flex:1 0 auto;text-align:center;padding:12px 14px;font-size:13px}
    .security-row div+div{border-left:1px solid #E2E8F0}
    .security-row b{font:600 17px var(--mono);margin-right:8px}
    .stApp button:not([role=tab]) p,.stApp [data-testid=stToggle] p{
        white-space:normal;overflow:visible;text-overflow:clip;line-height:1.4}
    .stApp [data-testid=stBaseButton-secondary],.stApp [data-testid=stBaseButton-primary]{height:auto;min-height:2.5rem}
    @media(max-width:760px){.command .brand{display:none}.command{gap:6px}.command .badge{font-size:11px;padding:3px 6px}}
    .metrics,.reading,.steps{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
    .brand{font-size:15px;font-weight:800;line-height:1.2;letter-spacing:.05em;color:#0F172A}
    .badge{display:inline-block;font:600 12px/1.4 var(--mono);border-radius:30px;padding:3px 9px;
        max-width:100%;overflow-wrap:anywhere;border:1px solid}
    .pulse{width:8px;height:8px;background:#047857;border-radius:50%;animation:pulse 2s infinite}
    .paused{background:#B45309;animation:none}
    @keyframes pulse{50%{box-shadow:0 0 0 5px #04785720}}
    @media(prefers-reduced-motion:reduce){.pulse{animation:none}}
    .metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));align-items:stretch}
    .metric{display:grid;gap:4px;min-width:0;color:#475569;font-size:13px}
    .metric strong{font:600 clamp(18px,1.6vw,26px) var(--mono);color:var(--ink);overflow-wrap:anywhere}
    .metric small{font:12px var(--mono)}
    .reading{justify-content:space-between;padding:7px 0;border-bottom:1px solid #F1F5F9;font-size:13px}
    .mini{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
    .mini div{background:#F8FAFC;padding:10px;border-radius:8px;font-size:13px;color:#475569}
    .mini b{display:block;font-size:16px;margin-top:4px}
    .mini b,.reading b,.mono,.stMain [data-testid=stText],.stMain [data-baseweb=select],
    .stMain [data-testid=stCaptionContainer] p{font-family:var(--mono);overflow-wrap:anywhere}
    .steps div{flex:1;min-width:145px;border-top:3px solid #CBD5E1;padding:10px 0;font-size:14px}
    .steps div.done{border-color:#047857;color:#047857}
    .steps div.broken{border-color:#B91C1C;color:#B91C1C}
    .ink-table{width:100%;font:13px var(--mono);border-collapse:collapse}
    .ink-table th,.ink-table td{padding:9px;text-align:right;border-bottom:1px solid #E2E8F0}
    .ink-table th:first-child,.ink-table td:first-child{text-align:left}
    .ink-table tr.applied{background:#ECFDF5;color:#047857;font-weight:600}
    @media(max-width:1050px){.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}}
    @media(max-width:460px){.metrics{grid-template-columns:1fr}}
    </style>
    """)


def badge(label, color=None):
    color = color or STATUS.get(label, BLUE)
    bg, border = PALETTE[color]
    return f'<span class="badge" style="color:{color};background:{bg};border-color:{border}">{escape(str(label))}</span>'


def status_pill(text, tone="neutral"):
    return badge(text, TONES[tone])


def _tile(label, value, note, color):
    return (
        f'<div class="metric" style="--ink:{color}"><span>{escape(str(label))}</span>'
        f"<strong>{escape(str(value))}</strong><small>{escape(str(note))}</small></div>"
    )


def render_kpi_card(label, value, delta=None, tone="neutral", subtext=None):
    note = " · ".join(str(x) for x in (delta, subtext) if x is not None)
    st.html(_tile(label, value, note, TONES[tone]))


def metrics(items):
    st.html('<div class="metrics">' + "".join(_tile(*row) for row in items) + "</div>")


def comparison(headers, rows):
    """Small, fixed comparison tables with an explicit active row."""
    heading = "".join(f'<th scope="col">{escape(label)}</th>' for label in headers)
    body = ""
    for selected, values in rows:
        cells = "".join(f"<td>{escape(str(v))}</td>" for v in values)
        body += f'<tr class="{"applied" if selected else ""}">{cells}</tr>'
    st.html(
        f'<div style="overflow-x:auto"><table class="ink-table"><thead><tr>{heading}</tr></thead><tbody>{body}</tbody></table></div>'
    )


def plot(fig):
    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="white",
        font_color="#475569",
        margin=dict(l=20, r=20, t=36, b=20),
        hoverlabel=dict(bgcolor="#0F172A", font_color="white"),
    )
    fig.update_xaxes(showgrid=False, automargin=True)
    fig.update_yaxes(gridcolor="#E2E8F0", automargin=True)
    st.plotly_chart(fig, width="stretch", theme=None, config={"displaylogo": False, "scrollZoom": False})


def card(name, stretch=False):
    return st.container(
        width="stretch", key="card_" + name, border=True, height="stretch" if stretch else "content"
    )


def readings(items):
    st.html(
        "<div>"
        + "".join(
            f'<div class="reading"><span>{escape(str(k))}</span><b>{escape(str(v))}</b></div>'
            for k, v in items
        )
        + "</div>"
    )


def title(text):
    st.subheader(text, anchor=False)


def table(frame):
    if frame.empty:
        st.caption("No records match this view.")
        return
    frame = frame.rename(columns=lambda col: col.replace("_", " ").capitalize())
    st.dataframe(
        frame,
        width="stretch",
        hide_index=True,
        row_height=38,
        column_config={
            "Sku": "SKU",
            "Id": "Shipment ID",
            "Shipment id": "Shipment ID",
            "Days until stockout": "Cover (days)",
            "Recommended reorder qty": "Reorder",
            "Estimated cost": st.column_config.NumberColumn(format="dollar"),
            "Unit cost": st.column_config.NumberColumn(format="dollar"),
        },
    )


def mini(items):
    st.html(
        '<section class="mini">'
        + "".join(f"<div>{escape(label)}<b>{escape(str(value))}</b></div>" for label, value in items)
        + "</section>"
    )


def pct(value):
    return min(1.0, max(0.0, float(value)))


def eta(t):
    if t["stalled_flag"]:
        return "STALLED"
    if t["eta_hours"] is None:
        return "Delivered" if t["status"] == "Delivered" else "Unavailable"
    return f"{t['eta_hours']:.1f} hrs"


def esg(kg):
    return badge(f"{kg:,.2f} kg CO₂e", TEAL)


def action(result, success):
    if result["success"]:
        st.session_state.notice = result.get("message") or success
        st.rerun()
    st.error(result.get("error") or result.get("message") or "Action declined")


def remember(key):
    st.session_state["saved_" + key] = st.session_state[key]


def restore_preferences():
    # Streamlit removes page-local widget values when changing routes.
    for key, default in (("auto_sync_enabled", True), ("include_aviation_rfi", False)):
        if key not in st.session_state or st.session_state[key] != st.session_state.get(
            "saved_" + key, default
        ):
            st.session_state[key] = st.session_state.get("saved_" + key, default)


@st.cache_resource
def cycle_gate(database):
    return Lock(), {"at": float("-inf"), "result": None}


def sync_cycle():
    restore_preferences()
    # Widget changes also rerun fragments. Advance at most once per interval.
    state = st.session_state
    if state.auto_sync_enabled and time.monotonic() - state.get("tick_at", -10) >= 4.8:
        # A second browser connected to this process must not advance the same trucks twice.
        lock, cycle = cycle_gate(str(db.DB_PATH))
        with lock:
            if time.monotonic() - cycle["at"] >= 4.8:
                started = time.monotonic()
                cycle["result"] = telemetry.run_auto_sync_cycle(advance_trucks=True)
                cycle["at"] = started
            state.last_sync_result = cycle["result"]
    return state.last_sync_result


def render_top_utility_bar():
    sync_cycle()
    state = st.session_state
    h = cloud_sync.get_sync_health()
    enabled = state.auto_sync_enabled
    chain = h["audit_chain_valid"]
    with st.container(key="utility", width="stretch"):
        st.html(f"""
        <div class="command">
          <span class="brand">DUNDER MIFFLIN · CONTROL TOWER</span>
          <i class="pulse {"" if enabled else "paused"}"></i>
          {badge("Live sync" if enabled else "Paused", GREEN if enabled else AMBER)}
          {badge("SHA-256 chain · " + ("Verified" if chain else "Broken"), GREEN if chain else RED)}
          <span class="cloud">Cloud · {"Live" if h["cloud_configured"] else "Edge-ready"}</span>
        </div>""")
    if "notice" in state:
        st.toast(state.pop("notice"))


@st.fragment(run_every="5s")
def render_sidebar():
    state = st.session_state
    if state.demo_seed:
        st.caption("Temporary SQLite demo database · Changes last until the server restarts.")
    with st.expander("Simulate Incident", icon=":material/tune:"):
        active = [r["shipment_id"] for r in telemetry.get_live_fleet_state()]
        current = state.selected_shipment_id
        sid = st.selectbox(
            "Active shipment",
            active,
            index=active.index(current) if current in active else 0,
            key="incident_target",
        )
        for label, (fn, kwargs) in INCIDENTS.items():
            if st.button(label, width="stretch", disabled=not sid):
                result = fn(shipment_id=sid, **kwargs)
                if result["success"]:
                    state.selected_shipment_id = sid
                    state.tick_at = time.monotonic()
                action(result, label)
        st.divider()
        generation = state.get("seed_generation", 0)
        confirm = st.checkbox("Confirm replacement of demo records", disabled=not state.demo_seed,
                              key=f"confirm_seed_{generation}")
        if st.button(
            "Reset Demo Seed",
            type="secondary",
            width="stretch",
            disabled=not (confirm and state.demo_seed),
        ):
            lock, cycle = cycle_gate(str(db.DB_PATH))
            with lock:
                db.reset_database()
                cycle.update(at=float("-inf"), result=None)
            state.seed_generation = generation + 1
            state.selected_shipment_id = "SHP-101"
            state.last_sync_result = None
            state.pop("tick_at", None)
            for key in ["auto", "pool", "prefer", "cap", "stock_target", "last_pin"]:
                state.pop(key, None)
            state.notice = "Demo seed restored"
            st.rerun()
        if not state.demo_seed:
            st.caption("Reset is available only on the disposable demo database.")
    with st.expander("Sync details"):
        h = cloud_sync.get_sync_health()
        cycle = state.last_sync_result
        readings([
            ("SQLite", h["db_journal_mode"].upper()),
            ("Pending outbox", h["pending_outbox"]),
            ("Last sync (UTC)", cycle["synced_at"][11:19] if cycle else "—"),
            ("New auto POs", cycle["auto_pos_created"] if cycle else "—"),
            ("Cloud result", cycle["cloud_status"] if cycle else "—"),
        ])
        if not state.get("saved_auto_sync_enabled", True):
            st.caption("Resume the stream on Live Fleet Map.")


def focus(sid):
    st.session_state.selected_shipment_id = sid


def choose_shipment(ids, key):
    selected = st.session_state.selected_shipment_id
    if selected not in ids:
        selected = ids[0]
    if st.session_state.get(key) != selected:
        st.session_state[key] = selected
    return st.selectbox("Shipment", ids, key=key, on_change=lambda: focus(st.session_state[key]))


def open_orders(sid):
    focus(sid)
    st.switch_page(ORDERS)


def governance():
    h = cloud_sync.get_sync_health()
    chain = db.verify_audit_chain()
    title("Audit integrity & cloud readiness")
    st.html(
        badge("SHA-256 · " + ("VERIFIED" if chain["valid"] else "BROKEN"), GREEN if chain["valid"] else RED)
    )
    st.caption(chain["details"])
    readings(
        [
            ("Chain entries", chain["total_entries"]),
            ("Audit events", h["total_audit_events"]),
            ("Journal", h["db_journal_mode"].upper()),
            ("Pending outbox", h["pending_outbox"]),
            ("Cloud configured", "Yes" if h["cloud_configured"] else "No"),
            ("Supabase schema flag", "Ready" if h["supabase_schema_ready"] else "Pending"),
        ]
    )
    st.caption(
        "Schema readiness is a local backend flag. Cloud status reflects configuration, not a remote probe."
    )
