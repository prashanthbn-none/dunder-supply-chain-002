"""Comprehensive 9-Suite Verification Harness for Dunder Mifflin Day 2 Backend."""

import json
import os
import pathlib
import sqlite3
import sys

# Ensure repo root is on sys.path when invoked as `python backend/verify_implementation.py`
ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.db import get_connection, reset_database, verify_audit_chain
from backend.shipments import update_shipment_status
from backend.packages import (
    get_shipment_packages,
    detect_cargo_anomalies,
    simulate_midroute_theft,
    simulate_cargo_split,
    export_forensic_incident_packet,
    reconcile_delivered_packages,
)
from backend.carbon import (
    CASE_WEIGHT_KG,
    get_sdg_dashboard_metrics,
    optimize_pareto_modes,
    export_scope3_audit_bundle,
)
from backend.inventory import (
    load_inventory,
    calculate_bulk_order_plan,
    consolidate_bulk_orders,
    get_replenishment_policy,
    update_replenishment_policy,
    run_auto_replenishment_check,
    approve_bulk_order,
    get_bulk_orders,
    find_rebalance_options,
    execute_interbranch_transfer,
)
from backend.telemetry import (
    run_auto_sync_cycle,
    get_live_fleet_state,
    simulate_detour,
    simulate_gps_blackout,
    simulate_gps_spoofing,
    simulate_highway_dwell,
    get_active_exceptions,
)
from backend.cloud_sync import get_sync_health


def run_all_suites() -> None:
    print("=== Resetting SQLite DB for clean 9-suite run ===")
    reset_database()

    # ------------------------------------------------------------------
    # SUITE 1: DB Integrity, WAL, valid_transitions, SHP-101 seed
    # ------------------------------------------------------------------
    with get_connection() as conn:
        assert conn.isolation_level is None, "isolation_level must be None"
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0].lower()
        assert mode == "wal", f"Expected WAL mode, got {mode}"
        # Trigger must reject invalid transition (Delivered -> In Transit)
        rejected = False
        try:
            conn.execute("UPDATE shipments SET status = 'In Transit' WHERE id = 'SHP-106'")
        except sqlite3.IntegrityError:
            rejected = True
        assert rejected, "valid_transitions trigger failed to block Delivered -> In Transit"

    shp101 = get_shipment_packages("SHP-101")
    assert shp101["seal_status"] == "BREACHED", f"Expected BREACHED on SHP-101, got {shp101['seal_status']}"
    assert shp101["expected_count"] == 10 and shp101["missing_count"] == 3, (
        f"Expected 3/10 missing on SHP-101, got {shp101['missing_count']}/{shp101['expected_count']}"
    )
    print("[PASS] Suite 1: DB WAL, valid_transitions trigger, SHP-101 BREACHED + 3/10 missing")

    # ------------------------------------------------------------------
    # SUITE 2: 4-Mode Carbon & 1.9x Aviation RFI Toggle
    # ------------------------------------------------------------------
    sdg_no_rfi = get_sdg_dashboard_metrics(include_aviation_rfi=False)
    sdg_rfi = get_sdg_dashboard_metrics(include_aviation_rfi=True)
    modes = sdg_no_rfi["sdg_9"]["9_1_2_modal_split"]
    assert len(modes) == 4, f"Expected 4 transport modes in SDG 9.1.2, got {list(modes.keys())}"
    assert sdg_rfi["sdg_13"]["13_1_total_co2e_kg"] > sdg_no_rfi["sdg_13"]["13_1_total_co2e_kg"], (
        "include_aviation_rfi=True must strictly increase total_co2e_kg"
    )
    print(f"[PASS] Suite 2: 4 modes ({len(modes)}) & RFI toggle ({sdg_no_rfi['sdg_13']['13_1_total_co2e_kg']} -> {sdg_rfi['sdg_13']['13_1_total_co2e_kg']} kg)")

    # ------------------------------------------------------------------
    # SUITE 3: Realistic Pareto Math & Clean Winner Flips
    # ------------------------------------------------------------------
    assert CASE_WEIGHT_KG == 20.0
    expected_winners = {"Eco-First": "Rail", "Balanced": "Truckload Dry Van", "Crisis": "Air Express"}
    for rfi in (False, True):
        for preset, expected in expected_winners.items():
            res = optimize_pareto_modes(279, distance_km=200.0, include_aviation_rfi=rfi, preset=preset)
            winner = next(x["mode"] for x in res if x["is_winner"])
            assert winner == expected, f"Preset {preset} (RFI={rfi}): expected {expected}, got {winner}"
    print("[PASS] Suite 3: Pareto 20kg/case cleanly flips Rail / Truckload / Air (RFI False & True)")

    # ------------------------------------------------------------------
    # SUITE 4: Auto-Sync Loop, Idempotency, Stalled Flag, Detour, Geofence Delivery
    # ------------------------------------------------------------------
    cycle1 = run_auto_sync_cycle(advance_trucks=True)
    assert "auto_pos_created" in cycle1
    cycle2 = run_auto_sync_cycle(advance_trucks=False)
    assert cycle2["auto_pos_created"] == 0, f"Idempotency failed: cycle2 created {cycle2['auto_pos_created']} POs"

    # Stalled flag check via highway dwell
    dwell_res = simulate_highway_dwell("SHP-102", minutes=45)
    assert dwell_res["success"]
    fleet = get_live_fleet_state()
    trk102 = next(t for t in fleet if t["shipment_id"] == "SHP-102")
    assert trk102["stalled_flag"] is True and trk102["eta_hours"] is None

    # Detour check (Harrisburg ~132 km)
    det_res = simulate_detour("SHP-103")
    assert det_res["success"] and det_res["cross_track_km"] == 132.0
    fleet = get_live_fleet_state()
    trk103 = next(t for t in fleet if t["shipment_id"] == "SHP-103")
    assert trk103["detour_flag"] == 1

    # Verified-units-only delivery reconciliation (SHP-101 has 3/10 missing -> only 7 boxes credited)
    inv_before = load_inventory()
    scr_before = int(inv_before[(inv_before["branch"] == "Scranton") & (inv_before["sku"] == "DM-A4-COPY")]["stock_on_hand"].iloc[0])
    update_shipment_status("SHP-101", "Delivered", "Scranton Warehouse")
    rec = reconcile_delivered_packages("SHP-101")
    assert rec["verified_units"] > 0 and rec["missing_units"] > 0
    inv_after = load_inventory()
    scr_after = int(inv_after[(inv_after["branch"] == "Scranton") & (inv_after["sku"] == "DM-A4-COPY")]["stock_on_hand"].iloc[0])
    assert scr_after == scr_before + rec["verified_units"], (
        f"Expected Scranton stock +{rec['verified_units']}, got +{scr_after - scr_before}"
    )
    print(f"[PASS] Suite 4: Auto-sync idempotent ({cycle1['auto_pos_created']}->0 POs), stalled_flag, detour, verified-only delivery (+{rec['verified_units']}, excluded {rec['missing_units']} stolen)")

    # ------------------------------------------------------------------
    # SUITE 5: All 5 Cargo Security Rules + Anti-Spoofing + Detention
    # ------------------------------------------------------------------
    reset_database()
    assert simulate_midroute_theft("SHP-102", missing_boxes=2)["success"]
    assert simulate_highway_dwell("SHP-102", minutes=45)["success"]
    assert simulate_gps_blackout("SHP-103")["success"]
    assert simulate_cargo_split("SHP-103", offset_km=15.0)["success"]
    assert simulate_gps_spoofing("SHP-104")["success"]

    # Inject warehouse detention (>120 free min inside geofence) on SHP-105
    with get_connection() as conn:
        conn.execute("""
            UPDATE truck_telemetry
            SET inside_geofence = 1, dwell_minutes = 180
            WHERE shipment_id = 'SHP-105' AND id = (SELECT MAX(id) FROM truck_telemetry WHERE shipment_id = 'SHP-105')
        """)
        conn.commit()
    run_auto_sync_cycle(advance_trucks=False)

    anomalies = detect_cargo_anomalies()
    found_types = {a["anomaly_type"] for a in anomalies}
    required_5 = {
        "MISSING_IN_TRANSIT",
        "UNAUTHORIZED_SEAL_BREACH",
        "SUSPECTED_PILFERAGE",
        "GPS_BLACKOUT_HIJACK_RISK",
        "CARGO_TRACTOR_SPLIT",
    }
    missing_rules = required_5 - found_types
    assert not missing_rules, f"Missing cargo security rules: {missing_rules}"

    with get_connection() as conn:
        det_alert = conn.execute(
            "SELECT payload_json FROM sync_outbox WHERE payload_json LIKE '%WAREHOUSE_DETENTION%' LIMIT 1"
        ).fetchone()
        assert det_alert is not None, "Detention alert ($75/hr > 120m) not enqueued"
        assert json.loads(det_alert["payload_json"])["detention_cost_usd"] == 75.0
    print(f"[PASS] Suite 5: All 5 cargo rules + GPS spoofing + highway dwell + $75/hr detention verified")

    # ------------------------------------------------------------------
    # SUITE 6: Forensics Packet + Cloud Health + Supabase Schema
    # ------------------------------------------------------------------
    packet = export_forensic_incident_packet("SHP-101")
    json.dumps(packet)  # must serialize cleanly
    assert packet["audit_chain_valid"] is True
    assert len(packet["packet_sha256"]) == 64
    health = get_sync_health()
    assert health["audit_chain_valid"] is True and health["db_journal_mode"] == "wal" and health["supabase_schema_ready"] is True and "pending_outbox" in health and "cloud_configured" in health
    schema_txt = (ROOT / "backend" / "supabase_schema.sql").read_text(encoding="utf-8")
    u = schema_txt.upper(); assert "IDEMPOTENCY_KEY" in u and "ROW LEVEL SECURITY" in u and "SUPABASE_REALTIME" in u
    csv_txt, _ = export_scope3_audit_bundle("csv", include_aviation_rfi=True)
    assert "Audit Log Hash" in csv_txt
    print("[PASS] Suite 6: Forensic SHA-256 packet, offline-safe cloud sync health, Supabase RLS/Realtime schema")

    # ------------------------------------------------------------------
    # SUITE 7: Inter-Branch Rebalancing
    # ------------------------------------------------------------------
    opts = find_rebalance_options()
    assert len(opts) >= 1, "Expected at least one inter-branch rebalance option"
    opt = opts[0]
    xfer = execute_interbranch_transfer(opt["from_branch"], opt["to_branch"], opt["sku"], min(10, opt["transfer_qty"]))
    assert xfer["success"] is True
    print(f"[PASS] Suite 7: Rebalance {opt['from_branch']} -> {opt['to_branch']} ({opt['sku']}, {xfer['qty']} units)")

    # ------------------------------------------------------------------
    # SUITE 8: Exception Queue Ranked Descending by impact_score_usd
    # ------------------------------------------------------------------
    exceptions = get_active_exceptions()
    assert len(exceptions) > 0
    for i in range(len(exceptions) - 1):
        assert exceptions[i]["impact_score_usd"] >= exceptions[i + 1]["impact_score_usd"]
    print(f"[PASS] Suite 8: {len(exceptions)} exceptions ranked desc (top=${exceptions[0]['impact_score_usd']:,.2f})")

    # ------------------------------------------------------------------
    # SUITE 9: Bulk EOQ/MOQ/Pallets/Tiers, Consolidation, Approval & Final Audit Chain
    # ------------------------------------------------------------------
    reset_database()
    plan = calculate_bulk_order_plan("Scranton", "DM-A4-COPY")
    assert plan["recommended_units"] >= plan["moq_units"]
    assert plan["recommended_units"] % 50 == 0
    assert isinstance(plan["overstock_warning"], bool) and len(plan["tiers"]) == 3

    cons = consolidate_bulk_orders()
    assert len(cons) >= 1 and any(c["co2e_saved_kg"] > 0 for c in cons)

    # Set low auto-approve threshold so auto-replenisher creates a PENDING_APPROVAL order, then approve & deliver it
    update_replenishment_policy(auto_approve_limit_usd=100.0, consolidate_bulk_orders=1)
    auto_res = run_auto_replenishment_check()
    assert auto_res["pending_approval"] >= 1
    pending_po = next(o for o in auto_res["orders"] if o["status"] == "PENDING_APPROVAL")
    app_res = approve_bulk_order(pending_po["po_id"])
    assert app_res["success"] is True and app_res["shipment_id"].startswith("SHP-")

    # Deliver that consolidated bulk shipment and verify multi-branch allocations_json crediting
    update_shipment_status(app_res["shipment_id"], "Delivered", "Scranton Warehouse")
    bulk_rec = reconcile_delivered_packages(app_res["shipment_id"])
    assert sum(bulk_rec["credited_allocations"].values()) == bulk_rec["verified_units"]

    # Final cryptographic audit chain check
    chain = verify_audit_chain()
    assert chain["valid"] is True, f"Audit chain broken: {chain}"
    print(f"[PASS] Suite 9: Bulk EOQ/Consolidation/Approval/Multi-branch delivery + SHA-256 chain valid ({chain['total_entries']} entries)")
    print("\nALL 9 VERIFICATION SUITES PASSED!")


if __name__ == "__main__":
    run_all_suites()
