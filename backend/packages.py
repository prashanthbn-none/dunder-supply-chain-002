"""Inside-the-Truck Package & Theft Tracking for Dunder Mifflin Supply Chain."""

import hashlib
import json
import math
from datetime import datetime
from typing import Dict, Any, List, Optional

from .db import get_connection, init_db, append_audit_event, verify_audit_chain

init_db()


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _ensure_pallet_gps_columns(conn) -> bool:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(truck_packages)").fetchall()}
    return "pallet_lat" in cols and "pallet_lon" in cols


def get_shipment_packages(shipment_id: str) -> Dict[str, Any]:
    """Returns summary, itemized package list, and scan timeline for a shipment."""
    with get_connection() as conn:
        shipment = conn.execute(
            "SELECT id, origin, destination, status FROM shipments WHERE id = ?",
            (shipment_id,),
        ).fetchone()
        if not shipment:
            return {
                "shipment_id": shipment_id,
                "error": "Shipment not found",
                "expected_count": 0, "verified_count": 0, "missing_count": 0,
                "tampered_count": 0, "loss_units": 0, "loss_value_usd": 0.0,
                "seal_status": "UNKNOWN", "custody_stage": "UNKNOWN",
                "packages": [], "scan_timeline": [],
            }

        has_pallet_gps = _ensure_pallet_gps_columns(conn)
        gps_cols = ", pallet_lat, pallet_lon" if has_pallet_gps else ""
        packages = conn.execute(f"""
            SELECT package_id, sku, units_per_box, weight_kg, unit_value_usd,
                   rfid_tag, expected_status, current_status, last_checkpoint, updated_at{gps_cols}
            FROM truck_packages
            WHERE shipment_id = ?
            ORDER BY package_id
        """, (shipment_id,)).fetchall()

        scans = conn.execute("""
            SELECT ps.package_id, ps.checkpoint_name, ps.scan_type, ps.lat, ps.lon,
                   ps.inside_geofence, ps.seal_intact, ps.scanned_at
            FROM package_scans ps
            WHERE ps.shipment_id = ?
            ORDER BY ps.scanned_at
        """, (shipment_id,)).fetchall()

        telemetry = conn.execute("""
            SELECT door_seal_status FROM truck_telemetry
            WHERE shipment_id = ?
            ORDER BY id DESC LIMIT 1
        """, (shipment_id,)).fetchone()

    seal_status = telemetry["door_seal_status"] if telemetry else "INTACT"
    expected_count = len(packages)
    verified_count = sum(1 for p in packages if p["current_status"] in ("DELIVERED", "VERIFIED", "IN_TRANSIT", "LOADED"))
    missing_count = sum(1 for p in packages if p["current_status"] == "MISSING")
    tampered_count = sum(1 for p in packages if p["current_status"] == "TAMPERED")
    loss_units = sum(p["units_per_box"] for p in packages if p["current_status"] in ("MISSING", "TAMPERED"))
    loss_value_usd = sum(
        p["units_per_box"] * p["unit_value_usd"]
        for p in packages if p["current_status"] in ("MISSING", "TAMPERED")
    )

    if shipment["status"] == "Delivered":
        custody_stage = "DELIVERED"
    elif missing_count > 0 or tampered_count > 0 or seal_status == "BREACHED":
        custody_stage = "COMPROMISED"
    elif shipment["status"] in ("In Transit", "Delayed"):
        custody_stage = "IN_TRANSIT"
    else:
        custody_stage = "UNKNOWN"

    return {
        "shipment_id": shipment_id,
        "origin": shipment["origin"],
        "destination": shipment["destination"],
        "shipment_status": shipment["status"],
        "expected_count": expected_count,
        "verified_count": verified_count,
        "missing_count": missing_count,
        "tampered_count": tampered_count,
        "loss_units": loss_units,
        "loss_value_usd": round(loss_value_usd, 2),
        "seal_status": seal_status,
        "custody_stage": custody_stage,
        "packages": [dict(p) for p in packages],
        "scan_timeline": [dict(s) for s in scans],
    }


def detect_cargo_anomalies() -> List[Dict[str, Any]]:
    """
    Evaluates all 5 deterministic cargo security rules:
    1. MISSING_IN_TRANSIT (origin vs. transit/checkpoint mismatch)
    2. UNAUTHORIZED_SEAL_BREACH (door_seal_status == 'BREACHED' outside geofence)
    3. SUSPECTED_PILFERAGE (missing/tampered after unscheduled stop or highway breach)
    4. GPS_BLACKOUT_HIJACK_RISK (gps_signal_ok == 0 outside geofence)
    5. CARGO_TRACTOR_SPLIT (covert pallet GPS > 5.0 km from tractor telemetry)
    """
    anomalies: List[Dict[str, Any]] = []
    now = datetime.utcnow().isoformat() + "Z"

    with get_connection() as conn:
        has_pallet_gps = _ensure_pallet_gps_columns(conn)
        active = conn.execute("""
            SELECT s.id as shipment_id, s.origin, s.destination, s.status,
                   tt.door_seal_status, tt.inside_geofence, tt.cross_track_km,
                   tt.gps_signal_ok, tt.lat, tt.lon, tt.dwell_minutes, tt.recorded_at
            FROM shipments s
            JOIN truck_telemetry tt ON s.id = tt.shipment_id
            WHERE s.status IN ('In Transit', 'Delayed', 'Missing')
            AND tt.id = (SELECT MAX(id) FROM truck_telemetry WHERE shipment_id = s.id)
        """).fetchall()

        for shipment in active:
            shipment_id = shipment["shipment_id"]
            origin = shipment["origin"]
            seal_status = shipment["door_seal_status"]
            inside_geofence = shipment["inside_geofence"]
            cross_track = shipment["cross_track_km"]
            gps_ok = shipment["gps_signal_ok"]

            # Rule 1: MISSING_IN_TRANSIT
            missing_packages = conn.execute("""
                SELECT COUNT(*) as cnt FROM truck_packages
                WHERE shipment_id = ? AND current_status = 'MISSING'
            """, (shipment_id,)).fetchone()
            if missing_packages and missing_packages["cnt"] > 0:
                anomalies.append({
                    "shipment_id": shipment_id,
                    "anomaly_type": "MISSING_IN_TRANSIT",
                    "severity": "HIGH",
                    "description": f"{missing_packages['cnt']} package(s) loaded at {origin} missing in transit",
                    "packages_affected": missing_packages["cnt"],
                    "detected_at": now,
                })
                _enqueue_anomaly_sync(shipment_id, "MISSING_IN_TRANSIT", missing_packages["cnt"])

            # Rule 2: UNAUTHORIZED_SEAL_BREACH
            if seal_status == "BREACHED" and inside_geofence == 0:
                anomalies.append({
                    "shipment_id": shipment_id,
                    "anomaly_type": "UNAUTHORIZED_SEAL_BREACH",
                    "severity": "CRITICAL",
                    "description": f"Door seal breached outside destination geofence (cross-track: {cross_track:.1f} km)",
                    "location": f"lat:{shipment['lat']:.4f}, lon:{shipment['lon']:.4f}",
                    "cross_track_km": cross_track,
                    "detected_at": now,
                })
                _enqueue_anomaly_sync(shipment_id, "UNAUTHORIZED_SEAL_BREACH", 1)

            # Rule 3: SUSPECTED_PILFERAGE
            pilfered = conn.execute("""
                SELECT COUNT(*) as cnt FROM truck_packages
                WHERE shipment_id = ?
                AND current_status IN ('MISSING', 'TAMPERED')
                AND last_checkpoint NOT LIKE '%Warehouse%'
            """, (shipment_id,)).fetchone()
            if pilfered and pilfered["cnt"] > 0:
                recent_telemetry = conn.execute("""
                    SELECT speed_kmh, dwell_minutes, lat FROM truck_telemetry
                    WHERE shipment_id = ?
                    ORDER BY id DESC LIMIT 5
                """, (shipment_id,)).fetchall()
                tamper_scans = conn.execute("""
                    SELECT COUNT(*) as cnt FROM package_scans
                    WHERE shipment_id = ? AND scan_type = 'TAMPER'
                """, (shipment_id,)).fetchone()
                unscheduled_stop = any(
                    (t["speed_kmh"] < 5.0 or t["dwell_minutes"] > 15) and t["lat"] != 0
                    for t in recent_telemetry
                )
                if unscheduled_stop or (tamper_scans and tamper_scans["cnt"] > 0):
                    anomalies.append({
                        "shipment_id": shipment_id,
                        "anomaly_type": "SUSPECTED_PILFERAGE",
                        "severity": "HIGH",
                        "description": f"{pilfered['cnt']} package(s) pilfered after unscheduled highway stop/breach",
                        "packages_affected": pilfered["cnt"],
                        "detected_at": now,
                    })
                    _enqueue_anomaly_sync(shipment_id, "SUSPECTED_PILFERAGE", pilfered["cnt"])

            # Rule 4: GPS_BLACKOUT_HIJACK_RISK
            if gps_ok == 0 and inside_geofence == 0:
                blackout_duration = conn.execute("""
                    SELECT COUNT(*) as cnt FROM truck_telemetry
                    WHERE shipment_id = ? AND gps_signal_ok = 0
                    AND id > (SELECT MAX(id) - 10 FROM truck_telemetry WHERE shipment_id = ?)
                """, (shipment_id, shipment_id)).fetchone()
                cnt = blackout_duration["cnt"] if blackout_duration else 1
                anomalies.append({
                    "shipment_id": shipment_id,
                    "anomaly_type": "GPS_BLACKOUT_HIJACK_RISK",
                    "severity": "CRITICAL",
                    "description": f"GPS signal lost ({cnt} blackout reading(s)) outside geofence",
                    "last_known_location": f"lat:{shipment['lat']:.4f}, lon:{shipment['lon']:.4f}",
                    "detected_at": now,
                })
                _enqueue_anomaly_sync(shipment_id, "GPS_BLACKOUT_HIJACK_RISK", cnt)

            # Rule 5: CARGO_TRACTOR_SPLIT (> 5.0 km between covert pallet GPS and tractor GPS)
            if has_pallet_gps:
                pallet_rows = conn.execute("""
                    SELECT package_id, pallet_lat, pallet_lon
                    FROM truck_packages
                    WHERE shipment_id = ?
                    AND pallet_lat IS NOT NULL AND pallet_lon IS NOT NULL
                    AND NOT (pallet_lat = 0 AND pallet_lon = 0)
                """, (shipment_id,)).fetchall()
                split_pkgs = []
                max_sep_km = 0.0
                for pr in pallet_rows:
                    sep = _haversine_km(shipment["lat"], shipment["lon"], pr["pallet_lat"], pr["pallet_lon"])
                    if sep > 5.0:
                        split_pkgs.append(pr["package_id"])
                        max_sep_km = max(max_sep_km, sep)
                if split_pkgs:
                    anomalies.append({
                        "shipment_id": shipment_id,
                        "anomaly_type": "CARGO_TRACTOR_SPLIT",
                        "severity": "CRITICAL",
                        "description": f"Covert pallet tracker separated {max_sep_km:.1f} km from tractor ({len(split_pkgs)} package(s))",
                        "packages_affected": len(split_pkgs),
                        "separation_km": round(max_sep_km, 2),
                        "detected_at": now,
                    })
                    _enqueue_anomaly_sync(shipment_id, "CARGO_TRACTOR_SPLIT", len(split_pkgs))

    return anomalies


def _enqueue_anomaly_sync(shipment_id: str, anomaly_type: str, count: int) -> None:
    from .cloud_sync import enqueue_sync
    now = datetime.utcnow().isoformat() + "Z"
    day_key = now[:13]  # hourly dedup window
    enqueue_sync("cargo_anomalies", f"{shipment_id}:{anomaly_type}:{day_key}", {
        "shipment_id": shipment_id,
        "anomaly_type": anomaly_type,
        "packages_affected": count,
        "detected_at": now,
    })


def simulate_midroute_theft(shipment_id: str, missing_boxes: int = 3) -> Dict[str, Any]:
    """Simulates unauthorized highway door breach outside geofence."""
    with get_connection() as conn:
        shipment = conn.execute(
            "SELECT id, status, origin, destination FROM shipments WHERE id = ?",
            (shipment_id,),
        ).fetchone()
        if not shipment:
            return {"success": False, "error": "Shipment not found"}
        if shipment["status"] not in ("In Transit", "Delayed"):
            return {"success": False, "error": f"Shipment not in transit (status: {shipment['status']})"}

        packages = conn.execute("""
            SELECT package_id, units_per_box, unit_value_usd, current_status
            FROM truck_packages
            WHERE shipment_id = ? AND current_status IN ('IN_TRANSIT', 'LOADED')
            ORDER BY package_id DESC
            LIMIT ?
        """, (shipment_id, missing_boxes)).fetchall()
        if not packages:
            return {"success": False, "error": "No packages available to mark missing"}

        now = datetime.utcnow().isoformat() + "Z"
        missing_count = len(packages)
        missing_units = sum(p["units_per_box"] for p in packages)
        missing_value = sum(p["units_per_box"] * p["unit_value_usd"] for p in packages)

        conn.execute("BEGIN IMMEDIATE;")
        try:
            for pkg in packages:
                conn.execute("""
                    UPDATE truck_packages
                    SET current_status = 'MISSING', last_checkpoint = 'HIGHWAY_BREACH', updated_at = ?
                    WHERE package_id = ?
                """, (now, pkg["package_id"]))
                conn.execute("""
                    INSERT INTO package_scans (package_id, shipment_id, checkpoint_name, scan_type,
                                               lat, lon, inside_geofence, seal_intact, scanned_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (pkg["package_id"], shipment_id, "UNSCHEDULED_HIGHWAY_STOP", "TAMPER",
                      0, 0, 0, 0, now))

            conn.execute("""
                UPDATE truck_telemetry
                SET door_seal_status = 'BREACHED'
                WHERE shipment_id = ? AND id = (
                    SELECT MAX(id) FROM truck_telemetry WHERE shipment_id = ?
                )
            """, (shipment_id, shipment_id))

            diff = json.dumps({
                "event": "SIMULATED_THEFT",
                "packages_missing": missing_count,
                "units_lost": missing_units,
                "value_lost_usd": round(missing_value, 2),
            })
            append_audit_event("truck_packages", shipment_id, diff, "simulator", conn=conn)

            conn.execute("""
                INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (f"theft:{shipment_id}:{now}", "cargo_theft", shipment_id, diff, now))
            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": str(e)}

    return {
        "success": True,
        "shipment_id": shipment_id,
        "packages_marked_missing": missing_count,
        "units_lost": missing_units,
        "value_lost_usd": round(missing_value, 2),
        "seal_status": "BREACHED",
        "message": f"Simulated theft on {shipment_id}: {missing_count} packages ({missing_units} units, ${missing_value:.2f}) stolen via highway door breach",
    }


def simulate_cargo_split(shipment_id: str = "SHP-103", offset_km: float = 15.0) -> Dict[str, Any]:
    """Shifts covert pallet GPS ~offset_km away from tractor to trigger CARGO_TRACTOR_SPLIT (> 5 km)."""
    with get_connection() as conn:
        if not _ensure_pallet_gps_columns(conn):
            return {"success": False, "error": "pallet_lat/pallet_lon columns missing"}

        telemetry = conn.execute("""
            SELECT lat, lon FROM truck_telemetry
            WHERE shipment_id = ?
            ORDER BY id DESC LIMIT 1
        """, (shipment_id,)).fetchone()
        if not telemetry:
            return {"success": False, "error": f"No telemetry found for {shipment_id}"}

        pkgs = conn.execute("""
            SELECT package_id FROM truck_packages
            WHERE shipment_id = ?
            ORDER BY package_id DESC LIMIT 3
        """, (shipment_id,)).fetchall()
        if not pkgs:
            return {"success": False, "error": f"No packages found for {shipment_id}"}

        # 1 deg latitude ~= 111.32 km
        dlat = offset_km / 111.32
        split_lat = round(telemetry["lat"] + dlat, 5)
        split_lon = round(telemetry["lon"] + 0.02, 5)
        actual_sep = round(_haversine_km(telemetry["lat"], telemetry["lon"], split_lat, split_lon), 2)
        now = datetime.utcnow().isoformat() + "Z"

        conn.execute("BEGIN IMMEDIATE;")
        try:
            for pkg in pkgs:
                conn.execute("""
                    UPDATE truck_packages
                    SET pallet_lat = ?, pallet_lon = ?, updated_at = ?
                    WHERE package_id = ?
                """, (split_lat, split_lon, now, pkg["package_id"]))

            diff = json.dumps({
                "event": "SIMULATED_CARGO_TRACTOR_SPLIT",
                "packages_split": len(pkgs),
                "pallet_lat": split_lat,
                "pallet_lon": split_lon,
                "separation_km": actual_sep,
            })
            append_audit_event("truck_packages", shipment_id, diff, "simulator", conn=conn)
            conn.execute("""
                INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (f"cargo_split:{shipment_id}:{now}", "cargo_split", shipment_id, diff, now))
            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": str(e)}

    return {
        "success": True,
        "shipment_id": shipment_id,
        "packages_split": len(pkgs),
        "separation_km": actual_sep,
        "pallet_lat": split_lat,
        "pallet_lon": split_lon,
        "message": f"Simulated covert pallet split on {shipment_id}: {actual_sep} km from tractor",
    }


def export_forensic_incident_packet(shipment_id: str) -> Dict[str, Any]:
    """Exports a tamper-evident forensic incident packet (JSON dict + SHA-256 audit slice)."""
    pkg_summary = get_shipment_packages(shipment_id)
    all_anomalies = [a for a in detect_cargo_anomalies() if a["shipment_id"] == shipment_id]
    chain_check = verify_audit_chain()

    with get_connection() as conn:
        telemetry_rows = conn.execute("""
            SELECT truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
                   door_seal_status, gps_signal_ok, inside_geofence, cross_track_km,
                   dwell_minutes, recorded_at
            FROM truck_telemetry
            WHERE shipment_id = ?
            ORDER BY id DESC LIMIT 20
        """, (shipment_id,)).fetchall()

        audit_rows = conn.execute("""
            SELECT id, entity_type, entity_id, diff_json, actor, created_at, prev_hash, entry_hash
            FROM audit_log
            WHERE entity_id = ? OR diff_json LIKE ?
            ORDER BY id ASC
        """, (shipment_id, f"%{shipment_id}%")).fetchall()

    packet = {
        "packet_version": "1.0",
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "shipment_id": shipment_id,
        "shipment_summary": {
            "origin": pkg_summary.get("origin"),
            "destination": pkg_summary.get("destination"),
            "shipment_status": pkg_summary.get("shipment_status"),
            "seal_status": pkg_summary.get("seal_status"),
            "custody_stage": pkg_summary.get("custody_stage"),
            "expected_count": pkg_summary.get("expected_count"),
            "verified_count": pkg_summary.get("verified_count"),
            "missing_count": pkg_summary.get("missing_count"),
            "loss_units": pkg_summary.get("loss_units"),
            "loss_value_usd": pkg_summary.get("loss_value_usd"),
        },
        "detected_anomalies": all_anomalies,
        "packages": pkg_summary.get("packages", []),
        "scan_timeline": pkg_summary.get("scan_timeline", []),
        "recent_telemetry": [dict(r) for r in telemetry_rows],
        "audit_log_slice": [dict(r) for r in audit_rows],
        "audit_chain_valid": bool(chain_check.get("valid", False)),
        "audit_chain_details": chain_check,
    }
    canonical = json.dumps(packet, sort_keys=True, default=str)
    packet["packet_sha256"] = hashlib.sha256(canonical.encode()).hexdigest()
    return packet


def reconcile_delivered_packages(shipment_id: str, conn=None) -> Dict[str, Any]:
    """
    Final dock barcode reconciliation on geofence arrival.
    Credits ONLY intact/verified units to inventory (never stolen/missing units)
    and honors bulk_orders.allocations_json for multi-branch consolidated loads.
    Idempotent across repeated calls.
    """
    now = datetime.utcnow().isoformat() + "Z"
    now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _run(c) -> Dict[str, Any]:
        pkgs = c.execute("""
            SELECT package_id, sku, units_per_box, current_status
            FROM truck_packages
            WHERE shipment_id = ?
        """, (shipment_id,)).fetchall()

        manifest_rows = c.execute("""
            SELECT id, branch, sku, quantity, received_to_inventory
            FROM shipment_manifest
            WHERE shipment_id = ?
        """, (shipment_id,)).fetchall()

        bo = c.execute("""
            SELECT po_id, sku, allocations_json, status
            FROM bulk_orders
            WHERE shipment_id = ?
        """, (shipment_id,)).fetchone()

        # Idempotency check
        if manifest_rows and all(r["received_to_inventory"] == 1 for r in manifest_rows):
            verified = sum(p["units_per_box"] for p in pkgs if p["current_status"] not in ("MISSING", "TAMPERED"))
            missing = sum(p["units_per_box"] for p in pkgs if p["current_status"] in ("MISSING", "TAMPERED"))
            return {
                "shipment_id": shipment_id,
                "already_reconciled": True,
                "verified_units": verified,
                "missing_units": missing,
                "total_units": verified + missing,
                "credited_allocations": {},
            }

        if pkgs:
            verified_pkgs = [p for p in pkgs if p["current_status"] not in ("MISSING", "TAMPERED")]
            missing_pkgs = [p for p in pkgs if p["current_status"] in ("MISSING", "TAMPERED")]
            verified_units = sum(p["units_per_box"] for p in verified_pkgs)
            missing_units = sum(p["units_per_box"] for p in missing_pkgs)
            total_units = verified_units + missing_units
            sku = pkgs[0]["sku"]

            for vp in verified_pkgs:
                if vp["current_status"] != "DELIVERED":
                    c.execute("""
                        UPDATE truck_packages
                        SET current_status = 'DELIVERED', last_checkpoint = 'DESTINATION_DOCK', updated_at = ?
                        WHERE package_id = ?
                    """, (now, vp["package_id"]))
                    c.execute("""
                        INSERT INTO package_scans (package_id, shipment_id, checkpoint_name, scan_type,
                                                   lat, lon, inside_geofence, seal_intact, scanned_at)
                        VALUES (?, ?, 'DESTINATION_DOCK', 'UNLOAD', 0, 0, 1, 1, ?)
                    """, (vp["package_id"], shipment_id, now))
        else:
            verified_units = sum(r["quantity"] for r in manifest_rows)
            missing_units = 0
            total_units = verified_units
            sku = manifest_rows[0]["sku"] if manifest_rows else None

        credited_allocations: Dict[str, int] = {}

        if bo and bo["allocations_json"]:
            allocs = json.loads(bo["allocations_json"])
            bo_sku = bo["sku"]
            total_alloc = sum(int(v) for v in allocs.values()) or 1
            ratio = min(1.0, verified_units / total_alloc)
            remaining = verified_units
            items = sorted(allocs.items(), key=lambda kv: kv[1], reverse=True)
            for idx, (branch, alloc_qty) in enumerate(items):
                if idx == len(items) - 1:
                    credit = max(0, remaining)
                else:
                    credit = int(round(alloc_qty * ratio))
                    remaining -= credit
                credited_allocations[branch] = credit
                if credit > 0:
                    c.execute("""
                        UPDATE inventory
                        SET stock_on_hand = stock_on_hand + ?, last_updated = ?
                        WHERE branch = ? AND sku = ?
                    """, (credit, now_local, branch, bo_sku))
                    c.execute("""
                        INSERT INTO stock_adjustments (timestamp, branch, sku, delta, reason, reference_type, reference_id)
                        VALUES (?, ?, ?, ?, ?, 'bulk_delivery_reconciled', ?)
                    """, (now_local, branch, bo_sku, credit, f"Verified bulk delivery {shipment_id} ({bo['po_id']})", shipment_id))
            c.execute("UPDATE bulk_orders SET status = 'DELIVERED' WHERE po_id = ?", (bo["po_id"],))
        elif manifest_rows:
            total_mf = sum(r["quantity"] for r in manifest_rows) or 1
            ratio = min(1.0, verified_units / total_mf)
            remaining = verified_units
            for idx, r in enumerate(manifest_rows):
                if idx == len(manifest_rows) - 1:
                    credit = max(0, remaining)
                else:
                    credit = int(round(r["quantity"] * ratio))
                    remaining -= credit
                credited_allocations[r["branch"]] = credited_allocations.get(r["branch"], 0) + credit
                if credit > 0:
                    c.execute("""
                        UPDATE inventory
                        SET stock_on_hand = stock_on_hand + ?, last_updated = ?
                        WHERE branch = ? AND sku = ?
                    """, (credit, now_local, r["branch"], r["sku"]))
                    c.execute("""
                        INSERT INTO stock_adjustments (timestamp, branch, sku, delta, reason, reference_type, reference_id)
                        VALUES (?, ?, ?, ?, ?, 'shipment_reconciled', ?)
                    """, (now_local, r["branch"], r["sku"], credit, f"Verified dock delivery {shipment_id}", shipment_id))

        c.execute("UPDATE shipment_manifest SET received_to_inventory = 1 WHERE shipment_id = ?", (shipment_id,))

        diff = json.dumps({
            "event": "DELIVERY_RECONCILED",
            "shipment_id": shipment_id,
            "verified_units": verified_units,
            "missing_units": missing_units,
            "credited_allocations": credited_allocations,
        })
        append_audit_event("shipment_reconciliation", shipment_id, diff, "geofence_engine", conn=c)
        c.execute("""
            INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
            VALUES (?, 'shipment_reconciliation', ?, ?, ?)
        """, (f"reconcile:{shipment_id}", shipment_id, diff, now))

        return {
            "shipment_id": shipment_id,
            "already_reconciled": False,
            "verified_units": verified_units,
            "missing_units": missing_units,
            "total_units": total_units,
            "credited_allocations": credited_allocations,
        }

    if conn is not None:
        return _run(conn)

    with get_connection() as own_conn:
        own_conn.execute("BEGIN IMMEDIATE;")
        try:
            res = _run(own_conn)
            own_conn.commit()
            return res
        except Exception:
            own_conn.rollback()
            raise


def get_reliable_incoming_for_inventory(branch: str, sku: str) -> int:
    """Calculate reliable incoming quantity for inventory, excluding stolen/missing packages."""
    with get_connection() as conn:
        result = conn.execute("""
            SELECT COALESCE(SUM(tp.units_per_box), 0) as reliable_qty
            FROM shipment_manifest sm
            JOIN shipments s ON sm.shipment_id = s.id
            JOIN truck_packages tp ON tp.shipment_id = s.id AND tp.sku = sm.sku
            WHERE sm.branch = ? AND sm.sku = ?
            AND sm.received_to_inventory = 0
            AND s.status IN ('In Transit', 'Delayed')
            AND tp.current_status NOT IN ('MISSING', 'TAMPERED')
        """, (branch, sku)).fetchone()
        return int(result["reliable_qty"]) if result else 0
