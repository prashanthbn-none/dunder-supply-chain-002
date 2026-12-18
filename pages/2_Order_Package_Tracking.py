"""Shipment ledger and chain of custody."""

import json

import pandas as pd
import streamlit as st

import ui_components as ui
from backend import carbon, inventory, packages, shipments, telemetry

RULES = {
    "MISSING_IN_TRANSIT": "Missing in transit",
    "UNAUTHORIZED_SEAL_BREACH": "Seal breaches",
    "SUSPECTED_PILFERAGE": "Pilferage",
    "GPS_BLACKOUT_HIJACK_RISK": "GPS blackouts",
    "CARGO_TRACTOR_SPLIT": "Cargo splits",
}


def cargo_alerts():
    alerts = packages.detect_cargo_anomalies()
    cells = []
    for rule, label in RULES.items():
        count = sum(a["anomaly_type"] == rule for a in alerts)
        color = ui.RED if count else ui.GREEN
        cells.append(f'<div><b style="color:{color}">{count}</b>{label}</div>')
    st.html('<div class="security-row">' + "".join(cells) + "</div>")
    if alerts:
        with st.expander(f"Cargo security · {len(alerts)} alerts"):
            for a in alerts:
                gap = f" · {a['separation_km']:.2f} km apart" if a.get("separation_km") is not None else ""
                st.text(f"{a['shipment_id']} · {RULES.get(a['anomaly_type'],a['anomaly_type'])} · {a['severity']}{gap}")
                st.write(a["description"])
                st.caption(f"Packages affected: {a.get('packages_affected', '—')} · {a['detected_at']}")


@st.fragment(run_every="5s")
def custody():
    ui.render_top_utility_bar()
    ledger = shipments.load_shipments().copy()
    if ledger.empty:
        st.info("No shipments recorded.")
        return
    sid = ui.choose_shipment(ledger["id"].unique().tolist(), "order_choice")
    overview, forensics = st.tabs(["Shipment Ledger & Alerts", f"{sid} Chain of Custody & Forensics"])
    with overview:
        cargo_alerts()
        shipment_ledger(ledger)
    with forensics:
        inspect_packages(sid)


def shipment_ledger(ledger):
    flags = inventory.flag_eta_anomalies()
    with ui.card("ledger"):
        ui.title("Shipment ledger")
        lookup, destination = st.columns([2, 1])
        query = lookup.text_input(
            "Shipment ID or supplier", icon=":material/search:", key="ledger_query"
        ).strip()
        branch = destination.selectbox(
            "Destination", ["All", *sorted(ledger["to"].unique())], key="ledger_branch"
        )
        statuses = st.multiselect(
            "Status", sorted(ledger["status"].unique()), placeholder="All shipment statuses"
        )
        if query:
            ledger = ledger[
                ledger["id"].str.contains(query, case=False, regex=False)
                | ledger["supplier"].str.contains(query, case=False, regex=False)
            ]
        if branch != "All":
            ledger = ledger[ledger["to"] == branch]
        if statuses:
            ledger = ledger[ledger["status"].isin(statuses)]
        trucks = {r["shipment_id"]: r for r in telemetry.get_live_fleet_state()}
        if ledger.empty:
            st.info("No matching shipments.")
            return
        ledger = ledger.copy()
        ledger["ETA"] = ledger["id"].map({sid: ui.eta(t) for sid, t in trucks.items()})
        ledger["CO₂e (kg)"] = [
            carbon.calculate_shipment_co2e(
                shipment_id=sid, include_aviation_rfi=st.session_state.include_aviation_rfi
            )
            for sid in ledger["id"]
        ]
        if not flags.empty and "shipment_id" in flags:
            ledger["ETA review"] = ledger["id"].isin(flags["shipment_id"]).map({True: "Flagged", False: "—"})
        elif not flags.empty:
            st.caption("ETA anomaly report")
            ui.table(flags)
        else:
            ledger["ETA review"] = "—"
        ledger = ledger.drop(columns=["needs_attention"], errors="ignore")
        ui.table(ledger)
        st.download_button(
            "Download filtered ledger",
            ledger.to_csv(index=False),
            "shipments.csv",
            "text/csv",
            width="content",
            on_click="ignore",
        )

def inspect_packages(sid):
    with ui.card("custody"):
        ui.title("Chain of custody")
        p = packages.get_shipment_packages(shipment_id=sid)
        st.text(f"{p['origin']} → {p['destination']}")
        breach = p["seal_status"] == "BREACHED"
        st.html(
            ui.badge(p["seal_status"], ui.RED if breach else ui.GREEN)
            + ui.badge(p["custody_stage"], ui.RED if breach else ui.TEAL)
        )
        end = "done" if p["shipment_status"] == "Delivered" else ""
        transit = "broken" if breach else "done"
        st.html(
            f'<div class="steps"><div class="done">01 · Origin Dock Loaded</div>'
            f'<div class="{transit}">02 · In-Transit Checkpoints & RFID Scans</div><div class="{end}">03 · Destination Warehouse Verification</div></div>'
        )
        st.caption("Verified units only credited on delivery; missing/tampered units excluded.")
        if breach or p["missing_count"] or p["tampered_count"]:
            st.warning(
                f"{sid} · {p['missing_count']}/{p['expected_count']} boxes missing · "
                f"{p['loss_units']} units (${p['loss_value_usd']:,.2f}) excluded from inventory."
            )
        ui.metrics(
            [
                ("Expected", p["expected_count"], "Manifest", ui.BLUE),
                ("Verified", f"{p['verified_count']} / {p['expected_count']}", "Confirmed", ui.GREEN),
                ("Missing", p["missing_count"], f"{p['tampered_count']} tampered", ui.AMBER),
                ("Financial loss", f"${p['loss_value_usd']:,.2f}", f"{p['loss_units']} units", ui.RED),
            ]
        )
        boxes = pd.DataFrame(p["packages"])
        if not boxes.empty:
            suspect = boxes.current_status.isin(["MISSING", "TAMPERED"])
            if suspect.any():
                st.html(
                    " ".join(
                        ui.badge(f"{b.package_id} · {b.current_status}", ui.RED)
                        for b in boxes[suspect].itertuples()
                    )
                )
            boxes = boxes.assign(review=suspect.map({True: "! EXCLUDED", False: ""}))
            boxes = boxes[
                [
                    "review",
                    "package_id",
                    "sku",
                    "rfid_tag",
                    "units_per_box",
                    "weight_kg",
                    "unit_value_usd",
                    "expected_status",
                    "current_status",
                    "last_checkpoint",
                    "pallet_lat",
                    "pallet_lon",
                    "updated_at",
                ]
            ]
        ui.table(boxes)
        with st.expander("RFID Scan Timeline", expanded=False):
            ui.table(pd.DataFrame(p["scan_timeline"]))
        packet = packages.export_forensic_incident_packet(shipment_id=sid)
        ok = packet["audit_chain_valid"]
        st.html(ui.badge("Audit chain " + ("verified" if ok else "FAILED"), ui.GREEN if ok else ui.RED))
        st.caption("Packet SHA-256 · " + packet["packet_sha256"])
        st.download_button(
            "Download forensic JSON",
            json.dumps(packet, indent=2),
            f"forensic_{sid}.json",
            "application/json",
            on_click="ignore",
            width="content",
        )


custody()
