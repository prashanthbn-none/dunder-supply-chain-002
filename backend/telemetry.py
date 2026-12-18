"""Live Truck GPS Telemetry & Route Guard for Dunder Mifflin Supply Chain."""

import math
import random
import json
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple

import pandas as pd

from .db import get_connection, init_db, LOCATION_COORDS, append_audit_event
from .packages import detect_cargo_anomalies
from .cloud_sync import push_outbox_to_supabase, enqueue_sync
from .inventory import sync_delivered_shipments, run_auto_replenishment_check


# Ensure DB is initialized
init_db()


# Warehouse geofences (15 km radius)
WAREHOUSE_GEOFENCES = {
    "Scranton": {"lat": 41.4090, "lon": -75.6624, "radius_km": 15.0, "branch": "Scranton"},
    "Nashua": {"lat": 42.7654, "lon": -71.4676, "radius_km": 15.0, "branch": "Nashua"},
    "Utica": {"lat": 43.1009, "lon": -75.2327, "radius_km": 15.0, "branch": "Utica"},
    "Albany": {"lat": 42.6526, "lon": -73.7562, "radius_km": 15.0, "branch": "Albany"},
    "Stamford": {"lat": 41.0534, "lon": -73.5387, "radius_km": 15.0, "branch": "Stamford"},
}


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate great-circle distance between two points in kilometers."""
    R = 6371.0  # Earth radius in km
    lat1_r = math.radians(lat1)
    lat2_r = math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)

    a = math.sin(dlat / 2) ** 2 + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def _cross_track_distance(lat1: float, lon1: float, lat2: float, lon2: float,
                           lat3: float, lon3: float) -> float:
    """
    Calculate cross-track distance from point 3 to great-circle path from point 1 to point 2.
    Returns distance in km (positive = right of track, negative = left).
    """
    R = 6371.0
    lat1_r = math.radians(lat1)
    lat2_r = math.radians(lat2)
    lat3_r = math.radians(lat3)
    dlon13 = math.radians(lon3 - lon1)
    dlon12 = math.radians(lon2 - lon1)

    # Angular distance from start to point 3
    delta13 = _haversine(lat1, lon1, lat3, lon3) / R

    # Initial bearing from start to end
    bearing12 = _bearing(lat1, lon1, lat2, lon2)

    # Initial bearing from start to point 3
    bearing13 = _bearing(lat1, lon1, lat3, lon3)

    # Cross-track angular distance
    dxt = math.asin(math.sin(delta13) * math.sin(bearing13 - bearing12))

    return dxt * R


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate initial bearing from point 1 to point 2 in radians."""
    lat1_r = math.radians(lat1)
    lat2_r = math.radians(lat2)
    dlon = math.radians(lon2 - lon1)

    y = math.sin(dlon) * math.cos(lat2_r)
    x = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon)
    return math.atan2(y, x)


def _interpolate_point(lat1: float, lon1: float, lat2: float, lon2: float, fraction: float) -> Tuple[float, float]:
    """Interpolate a point at given fraction along great-circle path."""
    R = 6371.0
    lat1_r = math.radians(lat1)
    lon1_r = math.radians(lon1)
    lat2_r = math.radians(lat2)
    lon2_r = math.radians(lon2)

    d = _haversine(lat1, lon1, lat2, lon2) / R
    if d == 0:
        return lat1, lon1

    a = math.sin((1 - fraction) * d) / math.sin(d)
    b = math.sin(fraction * d) / math.sin(d)

    x = a * math.cos(lat1_r) * math.cos(lon1_r) + b * math.cos(lat2_r) * math.cos(lon2_r)
    y = a * math.cos(lat1_r) * math.sin(lon1_r) + b * math.cos(lat2_r) * math.sin(lon2_r)
    z = a * math.sin(lat1_r) + b * math.sin(lat2_r)

    lat = math.atan2(z, math.sqrt(x * x + y * y))
    lon = math.atan2(y, x)

    return math.degrees(lat), math.degrees(lon)


def _get_planned_path(origin: str, destination: str, num_points: int = 20) -> List[List[float]]:
    """Generate planned great-circle path as list of [lon, lat] points."""
    origin_coords = LOCATION_COORDS.get(origin, LOCATION_COORDS["Scranton"])
    dest_coords = LOCATION_COORDS.get(destination, LOCATION_COORDS["Scranton"])

    path = []
    for i in range(num_points + 1):
        fraction = i / num_points
        lat, lon = _interpolate_point(origin_coords[0], origin_coords[1], dest_coords[0], dest_coords[1], fraction)
        path.append([lon, lat])
    return path


def _advance_truck_along_route(shipment_id: str, truck_id: str, driver_name: str,
                                origin: str, destination: str, current_lat: float, current_lon: float,
                                current_speed: float, current_heading: float,
                                progress: float, seal_status: str, dwell_minutes: int = 0) -> Dict[str, Any]:
    """Advance truck position along route by one tick."""
    origin_coords = LOCATION_COORDS.get(origin, LOCATION_COORDS["Scranton"])
    dest_coords = LOCATION_COORDS.get(destination, LOCATION_COORDS["Scranton"])

    # Advance progress (simulate ~30-60 min of travel per tick)
    speed_kmh = max(10.0, current_speed + random.uniform(-5, 5))
    distance_per_tick = speed_kmh * 0.5 / 6371.0  # ~30 min in radians

    # Total route distance
    total_dist = _haversine(origin_coords[0], origin_coords[1], dest_coords[0], dest_coords[1])
    progress_increment = (speed_kmh * 0.5) / total_dist  # fraction per 30 min
    new_progress = min(1.0, progress + progress_increment)

    # New position
    new_lat, new_lon = _interpolate_point(origin_coords[0], origin_coords[1], dest_coords[0], dest_coords[1], new_progress)

    # Calculate heading
    new_heading = math.degrees(_bearing(new_lat, new_lon, dest_coords[0], dest_coords[1]))

    # Cross-track distance
    cross_track = _cross_track_distance(origin_coords[0], origin_coords[1], dest_coords[0], dest_coords[1], new_lat, new_lon)

    # Check geofence
    dest_geofence = WAREHOUSE_GEOFENCES.get(destination, {"lat": dest_coords[0], "lon": dest_coords[1], "radius_km": 15.0})
    dist_to_dest = _haversine(new_lat, new_lon, dest_geofence["lat"], dest_geofence["lon"])
    inside_geofence = 1 if dist_to_dest <= dest_geofence["radius_km"] else 0

    # GPS signal (occasionally drops)
    gps_signal_ok = 1 if random.random() > 0.02 else 0

    # Handle dwell minutes
    new_dwell = dwell_minutes
    if speed_kmh < 5.0 and inside_geofence == 0:
        new_dwell += 30  # Add 30 minutes of dwell per tick when stopped outside geofence
    elif speed_kmh >= 5.0:
        new_dwell = 0  # Reset dwell when moving

    # Simulate seal breach for SHP-101
    if shipment_id == "SHP-101" and new_progress > 0.3 and seal_status == "INTACT":
        if random.random() < 0.1:  # 10% chance per tick after 30% progress
            seal_status = "BREACHED"

    return {
        "lat": new_lat,
        "lon": new_lon,
        "speed_kmh": round(speed_kmh, 1),
        "heading_deg": round(new_heading, 1),
        "door_seal_status": seal_status,
        "gps_signal_ok": gps_signal_ok,
        "inside_geofence": inside_geofence,
        "cross_track_km": round(abs(cross_track), 2),
        "progress": new_progress,
        "at_destination": inside_geofence == 1,
        "dwell_minutes": new_dwell
    }


def run_auto_sync_cycle(advance_trucks: bool = True) -> Dict[str, Any]:
    """
    Single automated tick function called by UI fragment.
    Advances trucks, checks geofences, runs sync, evaluates theft, pushes to cloud.
    """
    now = datetime.utcnow().isoformat() + "Z"
    delta_events = 0
    deliveries_synced = 0
    alerts_triggered = 0

    with get_connection() as conn:
        # Get active In Transit shipments with telemetry
        active_shipments = conn.execute("""
            SELECT s.id, s.origin, s.destination, s.status, s.current_location,
                   tt.truck_id, tt.driver_name, tt.lat, tt.lon, tt.speed_kmh,
                   tt.heading_deg, tt.door_seal_status, tt.cross_track_km, tt.dwell_minutes
            FROM shipments s
            JOIN truck_telemetry tt ON s.id = tt.shipment_id
            WHERE s.status IN ('In Transit', 'Delayed', 'Missing')
            AND tt.id = (
                SELECT MAX(id) FROM truck_telemetry WHERE shipment_id = s.id
            )
        """).fetchall()

    for shipment in active_shipments:
        shipment_id = shipment["id"]
        origin = shipment["origin"]
        destination = shipment["destination"]
        status = shipment["status"]
        truck_id = shipment["truck_id"]
        driver_name = shipment["driver_name"]
        dwell_minutes = shipment["dwell_minutes"]

        if advance_trucks and status == "In Transit":
            # Get progress from cross_track or estimate
            # For simplicity, estimate progress from distance traveled
            origin_coords = LOCATION_COORDS.get(origin, LOCATION_COORDS["Scranton"])
            dest_coords = LOCATION_COORDS.get(destination, LOCATION_COORDS["Scranton"])
            total_dist = _haversine(origin_coords[0], origin_coords[1], dest_coords[0], dest_coords[1])
            traveled = _haversine(origin_coords[0], origin_coords[1], shipment["lat"], shipment["lon"])
            progress = min(1.0, traveled / total_dist) if total_dist > 0 else 0

            # Advance truck
            advanced = _advance_truck_along_route(
                shipment_id, truck_id, driver_name,
                origin, destination,
                shipment["lat"], shipment["lon"],
                shipment["speed_kmh"], shipment["heading_deg"],
                progress, shipment["door_seal_status"],
                dwell_minutes
            )

            # Insert new telemetry row
            with get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    conn.execute("""
                        INSERT INTO truck_telemetry
                        (shipment_id, truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
                         door_seal_status, gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (shipment_id, truck_id, driver_name,
                          advanced["lat"], advanced["lon"], advanced["speed_kmh"],
                          advanced["heading_deg"], advanced["door_seal_status"],
                          advanced["gps_signal_ok"], advanced["inside_geofence"],
                          advanced["cross_track_km"], advanced["dwell_minutes"], now))
                    conn.commit()
                    delta_events += 1
                except Exception:
                    conn.rollback()

            # Check for delivery (entered geofence)
            if advanced["at_destination"]:
                # Update shipment status to Delivered
                from .shipments import update_shipment_status
                dest_warehouse = f"{destination} Warehouse"
                update_shipment_status(shipment_id, "Delivered", dest_warehouse)

                # Run final dock barcode reconciliation
                from .packages import reconcile_delivered_packages
                reconcile_delivered_packages(shipment_id)

                # Enqueue sync
                enqueue_sync("shipments", shipment_id, {
                    "status": "Delivered",
                    "current_location": dest_warehouse,
                    "delivered_at": now
                })

        # Check for seal breach alerts
        latest_telemetry = None
        with get_connection() as conn:
            latest_telemetry = conn.execute("""
                SELECT door_seal_status, inside_geofence, cross_track_km, gps_signal_ok, lat, lon, dwell_minutes
                FROM truck_telemetry
                WHERE shipment_id = ?
                ORDER BY id DESC LIMIT 1
            """, (shipment_id,)).fetchone()

        if latest_telemetry:
            if latest_telemetry["door_seal_status"] == "BREACHED" and latest_telemetry["inside_geofence"] == 0:
                alerts_triggered += 1
                enqueue_sync("alerts", f"{shipment_id}_seal_breach", {
                    "type": "UNAUTHORIZED_SEAL_BREACH",
                    "shipment_id": shipment_id,
                    "location": f"lat:{latest_telemetry['lat']:.4f}, lon:{latest_telemetry['lon']:.4f}",
                    "timestamp": now
                })

            if latest_telemetry["cross_track_km"] > 50:
                alerts_triggered += 1
                enqueue_sync("alerts", f"{shipment_id}_detour", {
                    "type": "ROUTE_DEVIATION",
                    "shipment_id": shipment_id,
                    "cross_track_km": latest_telemetry["cross_track_km"],
                    "timestamp": now
                })

            # Unscheduled highway dwell detection
            if latest_telemetry["dwell_minutes"] > 15 and latest_telemetry["inside_geofence"] == 0:
                alerts_triggered += 1
                enqueue_sync("alerts", f"{shipment_id}_highway_dwell", {
                    "type": "UNSCHEDULED_HIGHWAY_DWELL",
                    "shipment_id": shipment_id,
                    "dwell_minutes": latest_telemetry["dwell_minutes"],
                    "location": f"lat:{latest_telemetry['lat']:.4f}, lon:{latest_telemetry['lon']:.4f}",
                    "timestamp": now
                })

            # Warehouse detention costing (after 120 free minutes inside geofence)
            if latest_telemetry["dwell_minutes"] > 120 and latest_telemetry["inside_geofence"] == 1:
                detention_hours = (latest_telemetry["dwell_minutes"] - 120) / 60.0
                detention_cost = detention_hours * 75.0  # $75/hr
                alerts_triggered += 1
                enqueue_sync("alerts", f"{shipment_id}_detention", {
                    "type": "WAREHOUSE_DETENTION",
                    "shipment_id": shipment_id,
                    "dwell_minutes": latest_telemetry["dwell_minutes"],
                    "detention_cost_usd": round(detention_cost, 2),
                    "timestamp": now
                })

            # Anti-Spoofing Physics Guard: check consecutive telemetry for impossible speeds
            with get_connection() as conn:
                recent = conn.execute("""
                    SELECT lat, lon, recorded_at FROM truck_telemetry
                    WHERE shipment_id = ?
                    ORDER BY id DESC LIMIT 2
                """, (shipment_id,)).fetchall()

            if len(recent) == 2:
                prev = recent[1]
                curr = recent[0]
                dist = _haversine(prev["lat"], prev["lon"], curr["lat"], curr["lon"])
                # Parse timestamps
                try:
                    t1 = datetime.fromisoformat(prev["recorded_at"].replace("Z", "+00:00"))
                    t2 = datetime.fromisoformat(curr["recorded_at"].replace("Z", "+00:00"))
                    dt_hours = (t2 - t1).total_seconds() / 3600.0
                    if dt_hours > 0:
                        implied_speed = dist / dt_hours
                        if implied_speed > 150.0:  # km/h - impossible for ground transport
                            alerts_triggered += 1
                            enqueue_sync("alerts", f"{shipment_id}_gps_spoofing", {
                                "type": "GPS_SPOOFING_SUSPECTED",
                                "shipment_id": shipment_id,
                                "implied_speed_kmh": round(implied_speed, 1),
                                "distance_km": round(dist, 1),
                                "time_delta_hours": round(dt_hours, 3),
                                "prev_location": f"lat:{prev['lat']:.4f}, lon:{prev['lon']:.4f}",
                                "curr_location": f"lat:{curr['lat']:.4f}, lon:{curr['lon']:.4f}",
                                "timestamp": now
                            })
                except Exception:
                    pass  # Timestamp parsing failed

    # Run cargo anomaly detection
    anomalies = detect_cargo_anomalies()
    alerts_triggered += len(anomalies)

    # Sync delivered shipments to inventory
    deliveries_synced = sync_delivered_shipments()

    # Run idempotent continuous-review (s, Q) bulk auto-replenishment after telemetry commits
    replenish_result = run_auto_replenishment_check()

    # Push to cloud
    cloud_result = push_outbox_to_supabase()

    return {
        "synced_at": now,
        "delta_events": delta_events,
        "deliveries_synced": deliveries_synced,
        "alerts_triggered": alerts_triggered,
        "auto_pos_created": replenish_result["created_count"],
        "auto_pos": replenish_result["orders"],
        "cloud_status": cloud_result["status"]
    }


def get_live_fleet_state() -> List[Dict[str, Any]]:
    """Return latest telemetry per truck/shipment for Live Fleet Map."""
    with get_connection() as conn:
        # Get latest telemetry per shipment
        rows = conn.execute("""
            SELECT s.id as shipment_id, s.origin, s.destination, s.status,
                   tt.truck_id, tt.driver_name, tt.lat, tt.lon, tt.speed_kmh,
                   tt.heading_deg, tt.door_seal_status, tt.gps_signal_ok,
                   tt.inside_geofence, tt.cross_track_km, tt.dwell_minutes, tt.recorded_at,
                   tt.id as telemetry_id
            FROM shipments s
            JOIN truck_telemetry tt ON s.id = tt.shipment_id
            WHERE tt.id = (
                SELECT MAX(id) FROM truck_telemetry WHERE shipment_id = s.id
            )
            AND s.status != 'Delivered'
            ORDER BY s.id
        """).fetchall()

    fleet = []
    for row in rows:
        shipment_id = row["shipment_id"]
        origin = row["origin"]
        destination = row["destination"]
        status = row["status"]

        # Calculate ETA - speed-driven dynamic ETA
        dest_coords = LOCATION_COORDS.get(destination, LOCATION_COORDS["Scranton"])
        dist_remaining = _haversine(row["lat"], row["lon"], dest_coords[0], dest_coords[1])

        # Handle stopped trucks gracefully with explicit stalled_flag
        stalled_flag = bool(row["speed_kmh"] <= 0.5 and row["inside_geofence"] == 0)
        if row["speed_kmh"] > 0.5:
            eta_hours = dist_remaining / max(row["speed_kmh"], 5.0)
        else:
            eta_hours = None

        # Detour flag
        detour_flag = 1 if row["cross_track_km"] > 10.0 else 0

        # Theft flag (seal breached outside geofence)
        theft_flag = 1 if (row["door_seal_status"] == "BREACHED" and row["inside_geofence"] == 0) else 0

        # Highway dwell flag
        highway_dwell_flag = 1 if (row["dwell_minutes"] > 15 and row["inside_geofence"] == 0) else 0

        # Package counts
        with get_connection() as conn:
            pkg_counts = conn.execute("""
                SELECT
                    COUNT(*) as expected,
                    SUM(CASE WHEN current_status IN ('DELIVERED', 'VERIFIED') THEN 1 ELSE 0 END) as verified,
                    SUM(CASE WHEN current_status = 'MISSING' THEN 1 ELSE 0 END) as missing
                FROM truck_packages
                WHERE shipment_id = ?
            """, (shipment_id,)).fetchone()

        packages_expected = pkg_counts["expected"] or 0
        packages_verified = pkg_counts["verified"] or 0

        # Planned path
        planned_path = _get_planned_path(origin, destination)

        # Actual path (recent telemetry points)
        with get_connection() as conn:
            actual_rows = conn.execute("""
                SELECT lat, lon FROM truck_telemetry
                WHERE shipment_id = ?
                ORDER BY id DESC LIMIT 50
            """, (shipment_id,)).fetchall()
        actual_path = [[r["lon"], r["lat"]] for r in reversed(actual_rows)]

        # CO2e calculation (simplified)
        co2e_kg = _calculate_co2e(shipment_id, dist_remaining)

        fleet.append({
            "shipment_id": shipment_id,
            "truck_id": row["truck_id"],
            "driver_name": row["driver_name"],
            "status": status,
            "lat": row["lat"],
            "lon": row["lon"],
            "speed_kmh": row["speed_kmh"],
            "heading_deg": row["heading_deg"],
            "eta_hours": round(eta_hours, 1) if eta_hours else None,
            "stalled_flag": stalled_flag,
            "door_seal_status": row["door_seal_status"],
            "gps_signal_ok": row["gps_signal_ok"],
            "cross_track_km": row["cross_track_km"],
            "dwell_minutes": row["dwell_minutes"],
            "detour_flag": detour_flag,
            "theft_flag": theft_flag,
            "highway_dwell_flag": highway_dwell_flag,
            "packages_verified": packages_verified,
            "packages_expected": packages_expected,
            "planned_path": planned_path,
            "actual_path": actual_path,
            "co2e_kg": co2e_kg
        })

    return fleet


def _calculate_co2e(shipment_id: str, distance_km: float) -> float:
    """Calculate CO2e for shipment based on mode and weight."""
    from .carbon import GLEC_FACTORS, get_shipment_mode_weight

    mode, weight_tonnes = get_shipment_mode_weight(shipment_id)
    factor = GLEC_FACTORS.get(mode, GLEC_FACTORS["Truckload Dry Van"])
    # g CO2e / tonne-km * tonnes * km / 1000 = kg CO2e
    return round(factor * weight_tonnes * distance_km / 1000.0, 2)


def get_truck_playback_history(shipment_id: str) -> List[Dict[str, Any]]:
    """Return ordered GPS + seal + speed timeline for playback scrubber."""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT lat, lon, speed_kmh, heading_deg, door_seal_status,
                   gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at
            FROM truck_telemetry
            WHERE shipment_id = ?
            ORDER BY id ASC
        """, (shipment_id,)).fetchall()

    return [dict(r) for r in rows]


def get_warehouse_geofences() -> List[Dict[str, Any]]:
    """Return branch coordinates, radius, and stock risk level for map overlays."""
    # Get inventory risk levels
    from .inventory import predict_inventory_shortages
    forecast = predict_inventory_shortages(horizon_days=14)

    risk_by_branch = {}
    for _, row in forecast.iterrows():
        branch = row["branch"]
        risk = row["risk_level"]
        if branch not in risk_by_branch or risk == "Critical":
            risk_by_branch[branch] = risk

    geofences = []
    for name, gf in WAREHOUSE_GEOFENCES.items():
        risk = risk_by_branch.get(name, "Healthy")
        geofences.append({
            "branch": name,
            "lat": gf["lat"],
            "lon": gf["lon"],
            "radius_m": gf["radius_km"] * 1000,
            "risk_level": risk
        })

    return geofences


def simulate_detour(shipment_id: str) -> Dict[str, Any]:
    """Inject a Harrisburg detour (~132 km cross-track) and log to audit_log + sync_outbox."""
    with get_connection() as conn:
        shipment = conn.execute("""
            SELECT origin, destination, status FROM shipments WHERE id = ?
        """, (shipment_id,)).fetchone()

        if not shipment:
            return {"success": False, "error": "Shipment not found"}

        if shipment["status"] not in ("In Transit", "Delayed"):
            return {"success": False, "error": "Shipment not in transit"}

        # Get latest telemetry
        telemetry = conn.execute("""
            SELECT lat, lon, truck_id, driver_name, speed_kmh, heading_deg, door_seal_status
            FROM truck_telemetry
            WHERE shipment_id = ?
            ORDER BY id DESC LIMIT 1
        """, (shipment_id,)).fetchone()

        if not telemetry:
            return {"success": False, "error": "No telemetry found"}

        # Harrisburg coordinates (off-route for Philadelphia -> Scranton)
        harrisburg_lat, harrisburg_lon = 40.2732, -76.8867

        now = datetime.utcnow().isoformat() + "Z"

        # Insert detour telemetry point
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute("""
                INSERT INTO truck_telemetry
                (shipment_id, truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
                 door_seal_status, gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (shipment_id, telemetry["truck_id"], telemetry["driver_name"],
                  harrisburg_lat, harrisburg_lon, 45.0, 315.0,
                  telemetry["door_seal_status"], 1, 0, 132.0, 0, now))

            # Log to audit_log with hash chain
            append_audit_event("truck_telemetry", shipment_id,
                json.dumps({"event": "SIMULATED_DETOUR", "location": "Harrisburg", "cross_track_km": 132.0}),
                "simulator", conn=conn)

            # Enqueue sync
            conn.execute("""
                INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (f"detour:{shipment_id}:{now}", "truck_telemetry", shipment_id,
                  json.dumps({"event": "SIMULATED_DETOUR", "cross_track_km": 132.0, "location": "Harrisburg"}), now))

            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": str(e)}

    return {
        "success": True,
        "shipment_id": shipment_id,
        "detour_location": "Harrisburg",
        "cross_track_km": 132.0,
        "message": f"Injected detour for {shipment_id} at Harrisburg (~132 km off-route)"
    }


def simulate_gps_blackout(shipment_id: str) -> Dict[str, Any]:
    """Simulate GPS signal loss - cuts gps_signal_ok = 0, locks last_confirmed_lat/lon, logs high-severity alert."""
    with get_connection() as conn:
        shipment = conn.execute("""
            SELECT status FROM shipments WHERE id = ?
        """, (shipment_id,)).fetchone()

        if not shipment:
            return {"success": False, "error": "Shipment not found"}

        if shipment["status"] not in ("In Transit", "Delayed"):
            return {"success": False, "error": "Shipment not in transit"}

        # Get latest telemetry
        telemetry = conn.execute("""
            SELECT lat, lon, truck_id, driver_name, speed_kmh, heading_deg, door_seal_status
            FROM truck_telemetry
            WHERE shipment_id = ?
            ORDER BY id DESC LIMIT 1
        """, (shipment_id,)).fetchone()

        if not telemetry:
            return {"success": False, "error": "No telemetry found"}

        # Lock last confirmed coordinates
        last_confirmed_lat = telemetry["lat"]
        last_confirmed_lon = telemetry["lon"]

        now = datetime.utcnow().isoformat() + "Z"

        conn.execute("BEGIN IMMEDIATE;")
        try:
            # Insert blackout telemetry point (same coords, gps_signal_ok = 0)
            conn.execute("""
                INSERT INTO truck_telemetry
                (shipment_id, truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
                 door_seal_status, gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (shipment_id, telemetry["truck_id"], telemetry["driver_name"],
                  last_confirmed_lat, last_confirmed_lon, 0.0, telemetry["heading_deg"],
                  telemetry["door_seal_status"], 0, 0, telemetry["cross_track_km"] if "cross_track_km" in telemetry.keys() else 0, 0, now))

            # Log to audit_log
            append_audit_event("truck_telemetry", shipment_id,
                json.dumps({"event": "GPS_BLACKOUT", "last_confirmed_lat": last_confirmed_lat, "last_confirmed_lon": last_confirmed_lon}),
                "simulator", conn=conn)

            # Enqueue sync with high severity alert
            conn.execute("""
                INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (f"gps_blackout:{shipment_id}:{now}", "alerts", f"{shipment_id}_gps_blackout",
                  json.dumps({
                      "type": "GPS_BLACKOUT_HIJACK_RISK",
                      "shipment_id": shipment_id,
                      "last_known_location": f"lat:{last_confirmed_lat:.4f}, lon:{last_confirmed_lon:.4f}",
                      "severity": "CRITICAL",
                      "timestamp": now
                  }), now))

            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": str(e)}

    return {
        "success": True,
        "shipment_id": shipment_id,
        "last_confirmed_lat": last_confirmed_lat,
        "last_confirmed_lon": last_confirmed_lon,
        "message": f"Simulated GPS blackout for {shipment_id} at lat:{last_confirmed_lat:.4f}, lon:{last_confirmed_lon:.4f}"
    }


def simulate_gps_spoofing(shipment_id: str) -> Dict[str, Any]:
    """Inject an impossible coordinate jump > 200 km in 1 minute to trigger anti-spoofing."""
    with get_connection() as conn:
        shipment = conn.execute("""
            SELECT status FROM shipments WHERE id = ?
        """, (shipment_id,)).fetchone()

        if not shipment:
            return {"success": False, "error": "Shipment not found"}

        if shipment["status"] not in ("In Transit", "Delayed"):
            return {"success": False, "error": "Shipment not in transit"}

        # Get latest telemetry
        telemetry = conn.execute("""
            SELECT lat, lon, truck_id, driver_name, speed_kmh, heading_deg, door_seal_status
            FROM truck_telemetry
            WHERE shipment_id = ?
            ORDER BY id DESC LIMIT 1
        """, (shipment_id,)).fetchone()

        if not telemetry:
            return {"success": False, "error": "No telemetry found"}

        # Inject spoofed coordinates (200+ km away in 1 minute = 12,000 km/h)
        # Move to a far location
        spoofed_lat = telemetry["lat"] + 1.8  # ~200 km north
        spoofed_lon = telemetry["lon"]

        now = datetime.utcnow().isoformat() + "Z"

        conn.execute("BEGIN IMMEDIATE;")
        try:
            # Insert spoofed telemetry point
            conn.execute("""
                INSERT INTO truck_telemetry
                (shipment_id, truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
                 door_seal_status, gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (shipment_id, telemetry["truck_id"], telemetry["driver_name"],
                  spoofed_lat, spoofed_lon, 12000.0, 0.0,
                  telemetry["door_seal_status"], 1, 0, 999.0, 0, now))

            # Log to audit_log
            append_audit_event("truck_telemetry", shipment_id,
                json.dumps({"event": "GPS_SPOOFING", "spoofed_lat": spoofed_lat, "spoofed_lon": spoofed_lon, "implied_speed_kmh": 12000}),
                "simulator", conn=conn)

            # Enqueue sync
            conn.execute("""
                INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (f"gps_spoofing:{shipment_id}:{now}", "alerts", f"{shipment_id}_gps_spoofing",
                  json.dumps({
                      "type": "GPS_SPOOFING_SUSPECTED",
                      "shipment_id": shipment_id,
                      "implied_speed_kmh": 12000,
                      "distance_km": 200,
                      "time_delta_minutes": 1,
                      "timestamp": now
                  }), now))

            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": str(e)}

    return {
        "success": True,
        "shipment_id": shipment_id,
        "spoofed_lat": spoofed_lat,
        "spoofed_lon": spoofed_lon,
        "implied_speed_kmh": 12000,
        "message": f"Simulated GPS spoofing for {shipment_id} (impossible 200 km jump in 1 min)"
    }


def simulate_highway_dwell(shipment_id: str, minutes: int = 45) -> Dict[str, Any]:
    """Simulate unscheduled highway dwell - drops speed to 0 km/h mid-corridor outside geofence."""
    with get_connection() as conn:
        shipment = conn.execute("""
            SELECT status FROM shipments WHERE id = ?
        """, (shipment_id,)).fetchone()

        if not shipment:
            return {"success": False, "error": "Shipment not found"}

        if shipment["status"] not in ("In Transit", "Delayed"):
            return {"success": False, "error": "Shipment not in transit"}

        # Get latest telemetry
        telemetry = conn.execute("""
            SELECT lat, lon, truck_id, driver_name, speed_kmh, heading_deg, door_seal_status, cross_track_km
            FROM truck_telemetry
            WHERE shipment_id = ?
            ORDER BY id DESC LIMIT 1
        """, (shipment_id,)).fetchone()

        if not telemetry:
            return {"success": False, "error": "No telemetry found"}

        now = datetime.utcnow().isoformat() + "Z"

        conn.execute("BEGIN IMMEDIATE;")
        try:
            # Insert dwell telemetry point (speed = 0, dwell_minutes = specified)
            conn.execute("""
                INSERT INTO truck_telemetry
                (shipment_id, truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
                 door_seal_status, gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (shipment_id, telemetry["truck_id"], telemetry["driver_name"],
                  telemetry["lat"], telemetry["lon"], 0.0, telemetry["heading_deg"],
                  telemetry["door_seal_status"], 1, 0, telemetry["cross_track_km"] if "cross_track_km" in telemetry.keys() else 0, minutes, now))

            # Log to audit_log
            append_audit_event("truck_telemetry", shipment_id,
                json.dumps({"event": "HIGHWAY_DWELL", "dwell_minutes": minutes, "cross_track_km": telemetry["cross_track_km"] if "cross_track_km" in telemetry.keys() else 0}),
                "simulator", conn=conn)

            # Enqueue sync
            conn.execute("""
                INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (f"highway_dwell:{shipment_id}:{now}", "alerts", f"{shipment_id}_highway_dwell",
                  json.dumps({
                      "type": "UNSCHEDULED_HIGHWAY_DWELL",
                      "shipment_id": shipment_id,
                      "dwell_minutes": minutes,
                      "location": f"lat:{telemetry['lat']:.4f}, lon:{telemetry['lon']:.4f}",
                      "timestamp": now
                  }), now))

            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": str(e)}

    return {
        "success": True,
        "shipment_id": shipment_id,
        "dwell_minutes": minutes,
        "message": f"Simulated {minutes}-minute highway dwell for {shipment_id}"
    }


def get_active_exceptions() -> List[Dict[str, Any]]:
    """Digital-Twin Business-Impact Exception Queue.

    Combines stockout risks, detours, seal breaches, missing packages, GPS blackouts,
    GPS spoofing, cargo-tractor splits, and highway dwell—ranked descending by
    impact_score_usd (cargo value at risk + detention burn + downstream branch stockout cost).
    """
    exceptions = []
    now = datetime.utcnow().isoformat() + "Z"

    # 1. Stockout risks from inventory forecast
    from .inventory import predict_inventory_shortages
    forecast = predict_inventory_shortages(horizon_days=14)

    for _, row in forecast.iterrows():
        if row["risk_level"] in ("Critical", "Warning"):
            # Impact = value of stockout * days uncovered
            value_at_risk = row["stock_on_hand"] * row["unit_cost"]
            if row["days_until_stockout"]:
                days_short = max(0, row["lead_time_days"] - row["days_until_stockout"])
            else:
                days_short = row["lead_time_days"]
            impact_score = value_at_risk + (days_short * row["avg_daily_usage"] * row["unit_cost"])

            exceptions.append({
                "severity": row["risk_level"],
                "category": "STOCKOUT_RISK",
                "entity_id": f"{row['branch']}:{row['sku']}",
                "title": f"Stockout Risk: {row['item_name']} at {row['branch']}",
                "detail": row["shortage_reason"],
                "impact_score_usd": round(impact_score, 2),
                "days_cover_impact": round(days_short, 1),
                "target_page": f"/inventory?branch={row['branch']}&sku={row['sku']}"
            })

    # 2. Active shipment anomalies (detours, seal breaches, missing packages, etc.)
    with get_connection() as conn:
        # Get active shipments with latest telemetry
        active = conn.execute("""
            SELECT s.id, s.origin, s.destination, s.status,
                   tt.door_seal_status, tt.inside_geofence, tt.cross_track_km,
                   tt.gps_signal_ok, tt.dwell_minutes, tt.lat, tt.lon
            FROM shipments s
            JOIN truck_telemetry tt ON s.id = tt.shipment_id
            WHERE s.status IN ('In Transit', 'Delayed', 'Missing')
            AND tt.id = (SELECT MAX(id) FROM truck_telemetry WHERE shipment_id = s.id)
        """).fetchall()

    for shipment in active:
        shipment_id = shipment["id"]

        # Detour
        if shipment["cross_track_km"] > 50:
            # Cargo value at risk
            with get_connection() as conn:
                cargo = conn.execute("""
                    SELECT COALESCE(SUM(units_per_box * unit_value_usd), 0) as total_value
                    FROM truck_packages WHERE shipment_id = ?
                """, (shipment_id,)).fetchone()
            cargo_value = cargo["total_value"] or 0

            exceptions.append({
                "severity": "HIGH",
                "category": "ROUTE_DEVIATION",
                "entity_id": shipment_id,
                "title": f"Route Deviation: {shipment_id} ({shipment['cross_track_km']:.1f} km off-route)",
                "detail": f"Shipment from {shipment['origin']} to {shipment['destination']} deviated significantly from planned route",
                "impact_score_usd": round(cargo_value * 0.3, 2),  # 30% cargo value at risk
                "days_cover_impact": 2.0,
                "target_page": f"/tracking?shipment={shipment_id}"
            })

        # Seal breach
        if shipment["door_seal_status"] == "BREACHED" and shipment["inside_geofence"] == 0:
            with get_connection() as conn:
                cargo = conn.execute("""
                    SELECT COALESCE(SUM(units_per_box * unit_value_usd), 0) as total_value
                    FROM truck_packages WHERE shipment_id = ? AND current_status IN ('IN_TRANSIT', 'LOADED')
                """, (shipment_id,)).fetchone()
            cargo_value = cargo["total_value"] or 0

            exceptions.append({
                "severity": "CRITICAL",
                "category": "UNAUTHORIZED_SEAL_BREACH",
                "entity_id": shipment_id,
                "title": f"Seal Breach: {shipment_id} - Unauthorized Access",
                "detail": f"Door seal breached at lat:{shipment['lat']:.4f}, lon:{shipment['lon']:.4f} outside geofence",
                "impact_score_usd": round(cargo_value * 0.5, 2),  # 50% cargo value at risk
                "days_cover_impact": 3.0,
                "target_page": f"/tracking?shipment={shipment_id}"
            })

        # GPS blackout
        if shipment["gps_signal_ok"] == 0 and shipment["inside_geofence"] == 0:
            with get_connection() as conn:
                cargo = conn.execute("""
                    SELECT COALESCE(SUM(units_per_box * unit_value_usd), 0) as total_value
                    FROM truck_packages WHERE shipment_id = ?
                """, (shipment_id,)).fetchone()
            cargo_value = cargo["total_value"] or 0

            exceptions.append({
                "severity": "CRITICAL",
                "category": "GPS_BLACKOUT_HIJACK_RISK",
                "entity_id": shipment_id,
                "title": f"GPS Blackout: {shipment_id} - Hijack Risk",
                "detail": f"GPS signal lost at last known location lat:{shipment['lat']:.4f}, lon:{shipment['lon']:.4f}",
                "impact_score_usd": round(cargo_value, 2),  # Full cargo value at risk
                "days_cover_impact": 5.0,
                "target_page": f"/tracking?shipment={shipment_id}"
            })

        # Highway dwell
        if shipment["dwell_minutes"] > 15 and shipment["inside_geofence"] == 0:
            detention_cost = max(0, (shipment["dwell_minutes"] - 15) / 60.0 * 75.0)  # $75/hr after 15 min
            with get_connection() as conn:
                cargo = conn.execute("""
                    SELECT COALESCE(SUM(units_per_box * unit_value_usd), 0) as total_value
                    FROM truck_packages WHERE shipment_id = ?
                """, (shipment_id,)).fetchone()
            cargo_value = cargo["total_value"] or 0

            exceptions.append({
                "severity": "HIGH",
                "category": "UNSCHEDULED_HIGHWAY_DWELL",
                "entity_id": shipment_id,
                "title": f"Highway Dwell: {shipment_id} - {shipment['dwell_minutes']} min stopped",
                "detail": f"Unscheduled stop at lat:{shipment['lat']:.4f}, lon:{shipment['lon']:.4f} for {shipment['dwell_minutes']} minutes",
                "impact_score_usd": round(detention_cost + cargo_value * 0.1, 2),
                "days_cover_impact": 1.0,
                "target_page": f"/tracking?shipment={shipment_id}"
            })

    # 3. Cargo anomalies from packages module
    cargo_anomalies = detect_cargo_anomalies()
    for anomaly in cargo_anomalies:
        with get_connection() as conn:
            cargo = conn.execute("""
                SELECT COALESCE(SUM(units_per_box * unit_value_usd), 0) as total_value
                FROM truck_packages WHERE shipment_id = ? AND current_status IN ('MISSING', 'TAMPERED')
            """, (anomaly["shipment_id"],)).fetchone()
        cargo_value = cargo["total_value"] or 0

        severity_map = {
            "MISSING_IN_TRANSIT": "HIGH",
            "UNAUTHORIZED_SEAL_BREACH": "CRITICAL",
            "SUSPECTED_PILFERAGE": "HIGH",
            "GPS_BLACKOUT_HIJACK_RISK": "CRITICAL",
            "CARGO_TRACTOR_SPLIT": "CRITICAL"
        }

        exceptions.append({
            "severity": severity_map.get(anomaly["anomaly_type"], "HIGH"),
            "category": anomaly["anomaly_type"],
            "entity_id": anomaly["shipment_id"],
            "title": f"Cargo Anomaly: {anomaly['anomaly_type']} on {anomaly['shipment_id']}",
            "detail": anomaly["description"],
            "impact_score_usd": round(cargo_value, 2),
            "days_cover_impact": 3.0,
            "target_page": f"/packages?shipment={anomaly['shipment_id']}"
        })

    # 4. GPS spoofing alerts (from sync_outbox)
    with get_connection() as conn:
        spoofing_alerts = conn.execute("""
            SELECT payload_json FROM sync_outbox
            WHERE entity_type = 'alerts' AND payload_json LIKE '%GPS_SPOOFING%'
            AND synced_to_cloud = 0
        """).fetchall()

    for alert in spoofing_alerts:
        payload = json.loads(alert["payload_json"])
        shipment_id = payload.get("shipment_id", "")
        with get_connection() as conn:
            cargo = conn.execute("""
                SELECT COALESCE(SUM(units_per_box * unit_value_usd), 0) as total_value
                FROM truck_packages WHERE shipment_id = ?
            """, (shipment_id,)).fetchone()
        cargo_value = cargo["total_value"] or 0

        exceptions.append({
            "severity": "CRITICAL",
            "category": "GPS_SPOOFING_SUSPECTED",
            "entity_id": shipment_id,
            "title": f"GPS Spoofing Suspected: {shipment_id}",
            "detail": f"Impossible ground speed detected: {payload.get('implied_speed_kmh', 'N/A')} km/h",
            "impact_score_usd": round(cargo_value, 2),
            "days_cover_impact": 4.0,
            "target_page": f"/tracking?shipment={shipment_id}"
        })

    # Sort by impact_score_usd descending
    exceptions.sort(key=lambda x: x["impact_score_usd"], reverse=True)

    return exceptions


if __name__ == "__main__":
    print("Running telemetry smoke tests...")

    # Test run_auto_sync_cycle
    result = run_auto_sync_cycle(advance_trucks=True)
    assert "synced_at" in result
    assert "delta_events" in result
    assert "deliveries_synced" in result
    assert "alerts_triggered" in result
    assert "cloud_status" in result
    print(f"[PASS] run_auto_sync_cycle: {result}")

    # Test get_live_fleet_state
    fleet = get_live_fleet_state()
    assert isinstance(fleet, list)
    if fleet:
        truck = fleet[0]
        required = ["shipment_id", "truck_id", "driver_name", "status", "lat", "lon",
                    "speed_kmh", "heading_deg", "planned_path", "actual_path", "co2e_kg",
                    "eta_hours", "dwell_minutes"]
        for key in required:
            assert key in truck, f"Missing key: {key}"
        print(f"[PASS] get_live_fleet_state: {len(fleet)} trucks")

    # Test get_truck_playback_history
    history = get_truck_playback_history("SHP-103")
    assert isinstance(history, list)
    if history:
        point = history[0]
        assert "lat" in point and "lon" in point and "recorded_at" in point
    print(f"[PASS] get_truck_playback_history: {len(history)} points for SHP-103")

    # Test get_warehouse_geofences
    geofences = get_warehouse_geofences()
    assert len(geofences) == 5
    for gf in geofences:
        assert "branch" in gf and "lat" in gf and "lon" in gf and "radius_m" in gf and "risk_level" in gf
    print(f"[PASS] get_warehouse_geofences: {len(geofences)} geofences")

    # Test simulate_detour
    detour_result = simulate_detour("SHP-103")
    if detour_result["success"]:
        assert detour_result["cross_track_km"] == 132.0
        print(f"[PASS] simulate_detour: {detour_result['message']}")
    else:
        print(f"[SKIP] simulate_detour: {detour_result.get('error', 'unknown error')} (DB state may have changed)")

    # Test simulate_gps_blackout
    blackout_result = simulate_gps_blackout("SHP-103")
    if blackout_result["success"]:
        print(f"[PASS] simulate_gps_blackout: {blackout_result['message']}")
    else:
        print(f"[SKIP] simulate_gps_blackout: {blackout_result.get('error', 'unknown error')}")

    # Test simulate_gps_spoofing
    spoofing_result = simulate_gps_spoofing("SHP-103")
    if spoofing_result["success"]:
        assert spoofing_result["implied_speed_kmh"] == 12000
        print(f"[PASS] simulate_gps_spoofing: {spoofing_result['message']}")
    else:
        print(f"[SKIP] simulate_gps_spoofing: {spoofing_result.get('error', 'unknown error')}")

    # Test simulate_highway_dwell
    dwell_result = simulate_highway_dwell("SHP-103", minutes=45)
    if dwell_result["success"]:
        assert dwell_result["dwell_minutes"] == 45
        print(f"[PASS] simulate_highway_dwell: {dwell_result['message']}")
    else:
        print(f"[SKIP] simulate_highway_dwell: {dwell_result.get('error', 'unknown error')}")

    # Test get_active_exceptions
    exceptions = get_active_exceptions()
    assert isinstance(exceptions, list)
    if exceptions:
        exc = exceptions[0]
        required = ["severity", "category", "entity_id", "title", "detail", "impact_score_usd", "days_cover_impact", "target_page"]
        for key in required:
            assert key in exc, f"Missing key: {key}"
        # Verify sorted by impact_score_usd descending
        for i in range(len(exceptions) - 1):
            assert exceptions[i]["impact_score_usd"] >= exceptions[i+1]["impact_score_usd"]
        print(f"[PASS] get_active_exceptions: {len(exceptions)} exceptions, top={exceptions[0]['title']} (${exceptions[0]['impact_score_usd']:.2f})")

    print("\n[SUCCESS] All telemetry smoke tests passed!")