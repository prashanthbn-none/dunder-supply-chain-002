"""Smart Warehouse & Supply Chain Optimizer for Dunder Mifflin Supply Chain.

Implements Checkpoint 4: Multi-objective route optimization, smart warehouse monitoring,
and automated replenishment with RESTRICTED supplier exclusion.
"""

import math
import json
import hashlib
from datetime import datetime, date, timedelta
from typing import Dict, Any, List, Tuple, Optional
from heapq import heappush, heappop

from .db import get_connection, init_db, LOCATION_COORDS, append_audit_event
from .inventory import (
    load_inventory,
    compute_advanced_inventory_metrics,
    calculate_bulk_order_plan,
    adjust_stock,
    predict_inventory_shortages,
    get_restock_recommendations,
)
from .telemetry import get_active_exceptions, _haversine
from .suppliers import get_supplier_scorecard
from .carbon import GLEC_FACTORS, CASE_WEIGHT_KG

# Ensure DB is initialized
init_db()


# ============================================================
# Smart Warehouse Automated Monitor
# ============================================================

BRANCHES = ["Scranton", "Utica", "Albany", "Stamford", "Nashua"]


def _get_restricted_suppliers() -> List[str]:
    """Return list of RESTRICTED supplier names from CP3 scorecard."""
    scorecards = get_supplier_scorecard()
    restricted = []
    for sc in scorecards:
        if sc.get("trust_tier") == "RESTRICTED":
            restricted.append(sc["supplier_name"])
    return restricted


def _get_supplier_trust_tier(supplier_name: str) -> str:
    """Get trust tier for a supplier by name."""
    scorecards = get_supplier_scorecard()
    for sc in scorecards:
        if sc["supplier_name"] == supplier_name:
            return sc["trust_tier"]
    return "UNKNOWN"


def _compute_utilization_pct(stock: int, safety_stock: int, avg_daily_usage: float) -> float:
    """Compute inventory utilization percentage (stock relative to safety stock)."""
    if safety_stock <= 0:
        return 100.0
    return round((stock / safety_stock) * 100, 1)


def _compute_days_of_supply(stock: int, avg_daily_usage: float) -> float:
    """Compute days of supply remaining at current consumption rate."""
    if avg_daily_usage <= 0:
        return 999.0
    return round(stock / avg_daily_usage, 1)


def _get_inbound_eta_risk(branch: str, sku: str) -> Dict[str, Any]:
    """Assess inbound shipment ETA risk from telemetry exceptions."""
    exceptions = get_active_exceptions()
    for exc in exceptions:
        if exc["entity_id"] == f"{branch}:{sku}" or sku in exc.get("detail", ""):
            if exc["severity"] in ["CRITICAL", "HIGH"]:
                return {
                    "at_risk": True,
                    "risk_level": exc["severity"],
                    "reason": exc["title"],
                }
    return {"at_risk": False, "risk_level": "OK", "reason": ""}


def run_smart_warehouse_monitor() -> Dict[str, Any]:
    """
    Automated smart warehouse monitor across all 5 branches and all SKUs.

    Scans inventory levels, predicts shortages, assesses inbound risk, and generates
    automated replenishment triggers (excluding RESTRICTED suppliers).

    Returns:
        Dict with summary, branches, sku_alerts, auto_replenish_queue, excluded_suppliers, timestamp.
    """
    now = datetime.utcnow().isoformat() + "Z"
    restricted_suppliers = _get_restricted_suppliers()

    # Get inventory forecast
    forecast = predict_inventory_shortages(horizon_days=14)

    # Get restock recommendations
    restock_recs = get_restock_recommendations(forecast)

    sku_alerts = []
    auto_replenish_queue = []
    branch_summaries = {}

    for _, row in forecast.iterrows():
        branch = row["branch"]
        sku = row["sku"]
        item_name = row["item_name"]
        stock = row["stock_on_hand"]
        safety_stock = row["safety_stock"]
        avg_daily_usage = row["avg_daily_usage"]
        risk_level = row["risk_level"]
        days_until_stockout = row["days_until_stockout"]
        primary_supplier = row["primary_supplier"]
        lead_time_days = row["lead_time_days"]

        # Compute metrics
        utilization_pct = _compute_utilization_pct(stock, safety_stock, avg_daily_usage)
        days_of_supply = _compute_days_of_supply(stock, avg_daily_usage)
        inbound_risk = _get_inbound_eta_risk(branch, sku)

        # Determine automated status
        if risk_level == "Critical":
            status = "CRITICAL"
            recommended_action = "IMMEDIATE_REORDER"
        elif risk_level == "Warning":
            status = "REORDER_TRIGGERED"
            recommended_action = "SCHEDULE_REORDER"
        elif stock > safety_stock * 2.5:
            status = "SURPLUS_REBALANCE"
            recommended_action = "REDISTRIBUTE_TO_DEFICIT"
        else:
            status = "HEALTHY"
            recommended_action = "MONITOR"

        # Build SKU alert
        alert = {
            "branch": branch,
            "sku": sku,
            "item_name": item_name,
            "stock_on_hand": stock,
            "safety_stock": safety_stock,
            "utilization_pct": utilization_pct,
            "days_of_supply": days_of_supply,
            "days_until_stockout": days_until_stockout,
            "risk_level": risk_level,
            "status": status,
            "inbound_eta_risk": inbound_risk,
            "primary_supplier": primary_supplier,
            "supplier_trust_tier": _get_supplier_trust_tier(primary_supplier),
            "recommended_action": recommended_action,
        }
        sku_alerts.append(alert)

        # Add to auto-replenish queue if CRITICAL or REORDER_TRIGGERED and supplier not RESTRICTED
        if status in ["CRITICAL", "REORDER_TRIGGERED"]:
            if primary_supplier not in restricted_suppliers:
                # Get bulk order plan for recommended quantity
                bulk_plan = calculate_bulk_order_plan(branch=branch, sku=sku)
                if "error" not in bulk_plan:
                    auto_replenish_queue.append({
                        "branch": branch,
                        "sku": sku,
                        "item_name": item_name,
                        "recommended_units": bulk_plan["recommended_units"],
                        "estimated_cost_usd": bulk_plan["total_cost_usd"],
                        "primary_supplier": primary_supplier,
                        "supplier_trust_tier": bulk_plan.get("dual_sourcing_split", {}).get("primary_tier", "UNKNOWN"),
                        "status": status,
                    })
            else:
                # Log exclusion
                sku_alerts[-1]["excluded_from_auto_replenish"] = True
                sku_alerts[-1]["exclusion_reason"] = f"Primary supplier {primary_supplier} is RESTRICTED"

        # Update branch summary
        if branch not in branch_summaries:
            branch_summaries[branch] = {
                "branch": branch,
                "total_skus": 0,
                "critical_count": 0,
                "warning_count": 0,
                "healthy_count": 0,
                "surplus_count": 0,
            }

        branch_summaries[branch]["total_skus"] += 1
        if status == "CRITICAL":
            branch_summaries[branch]["critical_count"] += 1
        elif status == "REORDER_TRIGGERED":
            branch_summaries[branch]["warning_count"] += 1
        elif status == "SURPLUS_REBALANCE":
            branch_summaries[branch]["surplus_count"] += 1
        else:
            branch_summaries[branch]["healthy_count"] += 1

    # Log monitor event to audit_log (idempotent - once per hour)
    hour_key = now[:13]  # YYYY-MM-DDTHH
    monitor_idem_key = f"smart_warehouse_monitor:{hour_key}"

    with get_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM audit_log WHERE entity_id = ?",
            (monitor_idem_key,)
        ).fetchone()

        if not existing:
            diff = json.dumps({
                "event": "SMART_WAREHOUSE_MONITOR",
                "timestamp": now,
                "branches_scanned": len(BRANCHES),
                "total_alerts": len([a for a in sku_alerts if a["status"] != "HEALTHY"]),
                "auto_replenish_queue_size": len(auto_replenish_queue),
                "excluded_suppliers": restricted_suppliers,
            })
            append_audit_event("smart_warehouse_monitor", monitor_idem_key, diff, "optimizer", conn=conn)
            conn.commit()

    return {
        "summary": {
            "branches_scanned": len(BRANCHES),
            "total_skus_monitored": len(sku_alerts),
            "critical_alerts": len([a for a in sku_alerts if a["status"] == "CRITICAL"]),
            "reorder_triggered": len([a for a in sku_alerts if a["status"] == "REORDER_TRIGGERED"]),
            "surplus_rebalance": len([a for a in sku_alerts if a["status"] == "SURPLUS_REBALANCE"]),
            "healthy": len([a for a in sku_alerts if a["status"] == "HEALTHY"]),
        },
        "branches": list(branch_summaries.values()),
        "sku_alerts": sku_alerts,
        "auto_replenish_queue": auto_replenish_queue,
        "excluded_suppliers": restricted_suppliers,
        "timestamp": now,
    }


def ingest_warehouse_sensor_event(
    branch: str,
    sku: str,
    delta_qty: int,
    sensor_id: str = "RFID-DOCK-01",
    reason: str = "Automated shelf scan",
) -> Dict[str, Any]:
    """
    Ingest RFID/IoT shelf depletion or dock receipt event.

    Applies stock adjustment via inventory.adjust_stock, logs to audit_log + sync_outbox,
    re-runs monitor for the branch, and returns updated alert state.

    Args:
        branch: Branch name (e.g., "Scranton")
        sku: SKU identifier (e.g., "DM-A4-COPY")
        delta_qty: Quantity change (positive = receipt, negative = depletion)
        sensor_id: RFID sensor identifier
        reason: Reason for adjustment

    Returns:
        Dict with event, updated_stock, alert_status, recommended_action.
    """
    now = datetime.utcnow().isoformat() + "Z"

    # Apply stock adjustment
    success = adjust_stock(branch=branch, sku=sku, delta=delta_qty, reason=f"{sensor_id}: {reason}")

    if not success:
        return {
            "success": False,
            "error": f"Failed to adjust stock for {branch}/{sku}",
        }

    # Get updated stock level
    with get_connection() as conn:
        inv_row = conn.execute(
            "SELECT stock_on_hand, safety_stock, avg_daily_usage FROM inventory WHERE branch = ? AND sku = ?",
            (branch, sku)
        ).fetchone()

    if not inv_row:
        return {
            "success": False,
            "error": f"SKU {sku} not found at branch {branch}",
        }

    updated_stock = inv_row["stock_on_hand"]
    safety_stock = inv_row["safety_stock"]
    avg_daily_usage = inv_row["avg_daily_usage"]

    # Compute new status
    utilization_pct = _compute_utilization_pct(updated_stock, safety_stock, avg_daily_usage)
    days_of_supply = _compute_days_of_supply(updated_stock, avg_daily_usage)

    if updated_stock <= safety_stock * 0.5:
        alert_status = "CRITICAL"
        recommended_action = "IMMEDIATE_REORDER"
    elif updated_stock <= safety_stock:
        alert_status = "REORDER_TRIGGERED"
        recommended_action = "SCHEDULE_REORDER"
    elif updated_stock > safety_stock * 2.5:
        alert_status = "SURPLUS_REBALANCE"
        recommended_action = "REDISTRIBUTE_TO_DEFICIT"
    else:
        alert_status = "HEALTHY"
        recommended_action = "MONITOR"

    # Log to audit_log
    diff = json.dumps({
        "event": "WAREHOUSE_SENSOR_INGEST",
        "branch": branch,
        "sku": sku,
        "delta_qty": delta_qty,
        "sensor_id": sensor_id,
        "reason": reason,
        "updated_stock": updated_stock,
        "alert_status": alert_status,
    })

    with get_connection() as conn:
        append_audit_event("warehouse_sensor", f"{branch}:{sku}:{sensor_id}", diff, sensor_id, conn=conn)

        # Enqueue sync
        conn.execute("""
            INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
            VALUES (?, 'warehouse_sensor', ?, ?, ?)
        """, (f"sensor:{branch}:{sku}:{sensor_id}:{now}", f"{branch}:{sku}", diff, now))
        conn.commit()

    return {
        "success": True,
        "event": {
            "branch": branch,
            "sku": sku,
            "delta_qty": delta_qty,
            "sensor_id": sensor_id,
            "reason": reason,
            "timestamp": now,
        },
        "updated_stock": updated_stock,
        "safety_stock": safety_stock,
        "utilization_pct": utilization_pct,
        "days_of_supply": days_of_supply,
        "alert_status": alert_status,
        "recommended_action": recommended_action,
    }


# ============================================================
# Multi-Objective Delivery & Distribution Route Optimizer
# ============================================================

# Road network graph edges (Northeast corridor)
ROAD_NETWORK = {
    "Scranton": ["Philadelphia", "New York", "Albany", "Utica"],
    "Philadelphia": ["Scranton", "New York", "Harrisburg"],
    "Harrisburg": ["Philadelphia", "Pittsburgh"],
    "New York": ["Scranton", "Philadelphia", "Stamford", "Albany"],
    "Stamford": ["New York", "Hartford Transit"],
    "Albany": ["Scranton", "New York", "Utica", "Syracuse"],
    "Utica": ["Scranton", "Albany", "Syracuse", "Rochester Hub"],
    "Nashua": ["Albany", "Boston"],
    "Erie": ["Pittsburgh", "Cleveland"],
    "Pittsburgh": ["Harrisburg", "Erie", "Columbus"],
    "Syracuse": ["Albany", "Utica", "Rochester Hub", "Binghamton Hub"],
    "Rochester Hub": ["Utica", "Syracuse", "Buffalo"],
    "Buffalo": ["Rochester Hub", "Erie"],
    "Binghamton Hub": ["Syracuse", "Williamsport Depot"],
    "Williamsport Depot": ["Binghamton Hub", "Allentown Hub"],
    "Allentown Hub": ["Williamsport Depot", "Philadelphia"],
    "Hartford Transit": ["Stamford", "Boston"],
    "Boston": ["Nashua", "Hartford Transit"],
    "Cleveland": ["Erie", "Pittsburgh", "Columbus"],
    "Columbus": ["Pittsburgh", "Cleveland"],
}

# Fuel cost per km (USD) for trucking
FUEL_COST_PER_KM = 0.45  # ~$0.45/km diesel
TOLL_COST_PER_KM = 0.08  # ~$0.08/km tolls
AVG_TRUCK_SPEED_KMH = 65.0  # Average highway speed


def _build_graph_edges() -> Dict[Tuple[str, str], Dict[str, float]]:
    """Build weighted graph edges from road network with distances and costs."""
    edges = {}

    for origin, destinations in ROAD_NETWORK.items():
        if origin not in LOCATION_COORDS:
            continue

        origin_lat, origin_lon = LOCATION_COORDS[origin]

        for dest in destinations:
            if dest not in LOCATION_COORDS:
                continue

            dest_lat, dest_lon = LOCATION_COORDS[dest]

            # Haversine distance with 1.22x circuity factor for road distance
            haversine_km = _haversine(origin_lat, origin_lon, dest_lat, dest_lon)
            road_distance_km = haversine_km * 1.22

            # Cost calculations
            fuel_cost = road_distance_km * FUEL_COST_PER_KM
            toll_cost = road_distance_km * TOLL_COST_PER_KM
            total_cost_usd = fuel_cost + toll_cost

            # ETA in hours
            eta_hours = road_distance_km / AVG_TRUCK_SPEED_KMH

            # CO2e emissions (Truckload Dry Van: 93 g CO2e/tonne-km)
            # Assume 20 tonnes per truckload
            weight_tonnes = 20.0
            co2e_kg = (GLEC_FACTORS["Truckload Dry Van"] * weight_tonnes * road_distance_km) / 1000.0

            edges[(origin, dest)] = {
                "distance_km": road_distance_km,
                "cost_usd": total_cost_usd,
                "eta_hours": eta_hours,
                "co2e_kg": co2e_kg,
            }

            # Add reverse edge (bidirectional)
            edges[(dest, origin)] = edges[(origin, dest)]

    return edges


def _dijkstra_shortest_path(
    graph: Dict[Tuple[str, str], Dict[str, float]],
    origin: str,
    destination: str,
    objective: str = "balanced",
    avoid_incidents: bool = True,
) -> Tuple[List[str], Dict[str, float]]:
    """
    Run Dijkstra's algorithm to find shortest path based on objective.

    Objectives:
        - fastest: Minimize ETA hours
        - eco_first: Minimize CO2e emissions
        - balanced: Weighted combination of cost, time, and CO2e

    Returns:
        Tuple of (path, metrics) where path is list of locations and metrics is dict of totals.
    """
    # Priority queue: (cost, location, path)
    pq = [(0.0, origin, [origin])]
    visited = set()
    parent = {origin: None}
    dist = {origin: 0.0}

    while pq:
        current_cost, current_loc, current_path = heappop(pq)

        if current_loc == destination:
            # Reconstruct path from parent dictionary
            path = []
            node = destination
            while node is not None:
                path.append(node)
                node = parent.get(node)
            path.reverse()

            # Calculate total metrics
            total_distance = 0.0
            total_cost = 0.0
            total_eta = 0.0
            total_co2e = 0.0

            for i in range(len(path) - 1):
                edge = graph.get((path[i], path[i + 1]))
                if edge:
                    total_distance += edge["distance_km"]
                    total_cost += edge["cost_usd"]
                    total_eta += edge["eta_hours"]
                    total_co2e += edge["co2e_kg"]

            metrics = {
                "distance_km": total_distance,
                "cost_usd": total_cost,
                "eta_hours": total_eta,
                "co2e_kg": total_co2e,
            }

            return path, metrics

        if current_loc in visited:
            continue

        visited.add(current_loc)

        # Explore neighbors
        for (neighbor, edge_data) in graph.items():
            if neighbor[0] != current_loc:
                continue

            next_loc = neighbor[1]
            if next_loc in visited:
                continue

            # Calculate cost based on objective
            if objective == "fastest":
                cost = edge_data["eta_hours"]
            elif objective == "eco_first":
                cost = edge_data["co2e_kg"]
            else:  # balanced
                # Weighted: 40% cost, 30% time, 30% CO2e
                cost = (
                    0.4 * edge_data["cost_usd"] +
                    0.3 * edge_data["eta_hours"] * 100 +  # Scale time to comparable range
                    0.3 * edge_data["co2e_kg"]
                )

            # Apply incident penalty if avoiding incidents
            if avoid_incidents:
                exceptions = get_active_exceptions()
                for exc in exceptions:
                    if next_loc in exc.get("detail", "") or next_loc in exc.get("title", ""):
                        # Penalize this edge heavily
                        cost *= 10.0
                        break

            new_cost = current_cost + cost

            # Only update if we found a better path
            if next_loc not in dist or new_cost < dist[next_loc]:
                dist[next_loc] = new_cost
                parent[next_loc] = current_loc
                new_path = current_path + [next_loc]
                heappush(pq, (new_cost, next_loc, new_path))

    # No path found
    return [], {}


def optimize_delivery_route(
    origin: str,
    destination: str,
    mode: str = "balanced",
    avoid_incidents: bool = True,
) -> Dict[str, Any]:
    """
    Optimize delivery route between origin and destination using multi-objective Dijkstra.

    Args:
        origin: Starting location
        destination: Ending location
        mode: Optimization mode ("fastest", "eco_first", "balanced")
        avoid_incidents: Whether to penalize corridors with active telemetry exceptions

    Returns:
        Dict with origin, destination, mode, recommended_path, recommended_coords,
        baseline_path, baseline_coords, distance_km, baseline_distance_km, eta_hours,
        cost_usd, co2e_kg, savings, avoided_incidents, rationale.
    """
    # Build graph
    graph = _build_graph_edges()

    # Run optimized path
    recommended_path, recommended_metrics = _dijkstra_shortest_path(
        graph, origin, destination, objective=mode, avoid_incidents=avoid_incidents
    )

    # Run baseline (no incident avoidance)
    baseline_path, baseline_metrics = _dijkstra_shortest_path(
        graph, origin, destination, objective=mode, avoid_incidents=False
    )

    if not recommended_path or not baseline_path:
        return {
            "error": f"No valid route found from {origin} to {destination}",
        }

    # Convert paths to coordinates
    recommended_coords = [LOCATION_COORDS[loc] for loc in recommended_path if loc in LOCATION_COORDS]
    baseline_coords = [LOCATION_COORDS[loc] for loc in baseline_path if loc in LOCATION_COORDS]

    # Calculate savings
    km_saved = baseline_metrics["distance_km"] - recommended_metrics["distance_km"]
    hours_saved = baseline_metrics["eta_hours"] - recommended_metrics["eta_hours"]
    usd_saved = baseline_metrics["cost_usd"] - recommended_metrics["cost_usd"]
    co2e_saved_kg = baseline_metrics["co2e_kg"] - recommended_metrics["co2e_kg"]

    # Identify avoided incidents
    avoided_incidents = []
    if avoid_incidents and abs(km_saved) > 0.1:
        exceptions = get_active_exceptions()
        for exc in exceptions:
            for loc in recommended_path:
                if loc in exc.get("detail", "") or loc in exc.get("title", ""):
                    avoided_incidents.append({
                        "location": loc,
                        "incident_type": exc["category"],
                        "severity": exc["severity"],
                    })

    # Generate rationale
    rationale_parts = []
    if mode == "fastest":
        rationale_parts.append(f"Optimized for speed: {recommended_metrics['eta_hours']:.1f}h ETA")
    elif mode == "eco_first":
        rationale_parts.append(f"Optimized for sustainability: {recommended_metrics['co2e_kg']:.1f}kg CO2e")
    else:
        rationale_parts.append(f"Balanced optimization: ${recommended_metrics['cost_usd']:.2f} cost, {recommended_metrics['eta_hours']:.1f}h ETA")

    if km_saved > 0.1:
        rationale_parts.append(f"Saved {km_saved:.1f}km by avoiding incident corridors")

    rationale = ". ".join(rationale_parts)

    return {
        "origin": origin,
        "destination": destination,
        "mode": mode,
        "recommended_path": recommended_path,
        "recommended_coords": recommended_coords,
        "baseline_path": baseline_path,
        "baseline_coords": baseline_coords,
        "distance_km": round(recommended_metrics["distance_km"], 1),
        "baseline_distance_km": round(baseline_metrics["distance_km"], 1),
        "eta_hours": round(recommended_metrics["eta_hours"], 1),
        "cost_usd": round(recommended_metrics["cost_usd"], 2),
        "co2e_kg": round(recommended_metrics["co2e_kg"], 2),
        "savings": {
            "km_saved": round(km_saved, 1),
            "hours_saved": round(hours_saved, 1),
            "usd_saved": round(usd_saved, 2),
            "co2e_saved_kg": round(co2e_saved_kg, 2),
        },
        "avoided_incidents": avoided_incidents,
        "rationale": rationale,
    }


def optimize_distribution_plan(priority: str = "balanced") -> Dict[str, Any]:
    """
    Solve consolidated multi-stop delivery plan serving CRITICAL/REORDER_TRIGGERED branches.

    Uses nearest-neighbor + 2-opt TSP improvement to optimize route from trusted supplier hubs
    or surplus branches to deficit branches.

    Args:
        priority: Optimization priority ("balanced", "fastest", "eco_first")

    Returns:
        Dict with priority, stops, route_coords, selected_suppliers, excluded_suppliers,
        baseline_distance_km, optimized_distance_km, baseline_cost_usd, optimized_cost_usd,
        baseline_co2e_kg, optimized_co2e_kg, cost_savings_pct, co2e_savings_pct, dispatch_manifest.
    """
    # Run smart warehouse monitor to identify deficit branches
    monitor_result = run_smart_warehouse_monitor()
    sku_alerts = monitor_result["sku_alerts"]
    excluded_suppliers = monitor_result["excluded_suppliers"]

    # Filter CRITICAL and REORDER_TRIGGERED alerts
    deficit_branches = set()
    for alert in sku_alerts:
        if alert["status"] in ["CRITICAL", "REORDER_TRIGGERED"]:
            deficit_branches.add(alert["branch"])

    if not deficit_branches:
        return {
            "priority": priority,
            "stops": [],
            "message": "No deficit branches requiring replenishment",
        }

    # Identify trusted supplier hubs (exclude RESTRICTED)
    supplier_hubs = {}
    scorecards = get_supplier_scorecard()
    for sc in scorecards:
        if sc["trust_tier"] not in ["RESTRICTED"]:
            # Map supplier to their location (simplified: use their address city)
            supplier_name = sc["supplier_name"]
            # Default to Philadelphia for suppliers without specific location
            supplier_hubs[supplier_name] = "Philadelphia"

    # Build delivery stops (simplified: one stop per deficit branch)
    stops = list(deficit_branches)

    if not stops:
        return {
            "priority": priority,
            "stops": [],
            "message": "No stops to optimize",
        }

    # Build graph for optimization
    graph = _build_graph_edges()

    # Nearest-neighbor TSP from Philadelphia (central hub)
    start_location = "Philadelphia"
    current = start_location
    unvisited = set(stops)
    optimized_route = [start_location]

    while unvisited:
        # Find nearest unvisited stop
        nearest = None
        min_distance = float("inf")

        for stop in unvisited:
            edge = graph.get((current, stop))
            if edge and edge["distance_km"] < min_distance:
                min_distance = edge["distance_km"]
                nearest = stop

        if nearest is None:
            break

        optimized_route.append(nearest)
        unvisited.remove(nearest)
        current = nearest

    # 2-opt improvement (reverse segments if it reduces distance)
    def calculate_route_distance(route: List[str]) -> float:
        total = 0.0
        for i in range(len(route) - 1):
            edge = graph.get((route[i], route[i + 1]))
            if edge:
                total += edge["distance_km"]
        return total

    def two_opt_improve(route: List[str]) -> List[str]:
        best_route = route.copy()
        best_distance = calculate_route_distance(best_route)
        improved = True

        while improved:
            improved = False
            for i in range(1, len(best_route) - 1):
                for j in range(i + 1, len(best_route)):
                    new_route = best_route[:i] + best_route[i:j + 1][::-1] + best_route[j + 1:]
                    new_distance = calculate_route_distance(new_route)
                    if new_distance < best_distance:
                        best_route = new_route
                        best_distance = new_distance
                        improved = True

        return best_route

    optimized_route = two_opt_improve(optimized_route)

    # Calculate baseline (point-to-point LTL dispatch)
    baseline_distance = 0.0
    baseline_cost = 0.0
    baseline_co2e = 0.0

    for stop in stops:
        edge = graph.get((start_location, stop))
        if edge:
            baseline_distance += edge["distance_km"] * 2  # Round trip
            baseline_cost += edge["cost_usd"] * 2
            baseline_co2e += edge["co2e_kg"] * 2

    # Calculate optimized (consolidated truckload)
    optimized_distance = calculate_route_distance(optimized_route)
    optimized_cost = 0.0
    optimized_co2e = 0.0

    for i in range(len(optimized_route) - 1):
        edge = graph.get((optimized_route[i], optimized_route[i + 1]))
        if edge:
            optimized_cost += edge["cost_usd"]
            optimized_co2e += edge["co2e_kg"]

    # Calculate savings
    cost_savings_pct = ((baseline_cost - optimized_cost) / baseline_cost * 100) if baseline_cost > 0 else 0
    co2e_savings_pct = ((baseline_co2e - optimized_co2e) / baseline_co2e * 100) if baseline_co2e > 0 else 0

    # Build dispatch manifest
    dispatch_manifest = []
    for i, stop in enumerate(optimized_route[1:], 1):  # Skip starting hub
        # Find which SKUs need replenishment at this stop
        stop_skus = [a for a in sku_alerts if a["branch"] == stop and a["status"] in ["CRITICAL", "REORDER_TRIGGERED"]]

        for alert in stop_skus:
            dispatch_manifest.append({
                "stop_order": i,
                "branch": stop,
                "sku": alert["sku"],
                "item_name": alert["item_name"],
                "recommended_units": alert.get("recommended_units", 100),
                "status": alert["status"],
            })

    # Convert route to coordinates
    route_coords = [LOCATION_COORDS[loc] for loc in optimized_route if loc in LOCATION_COORDS]

    return {
        "priority": priority,
        "stops": optimized_route[1:],  # Exclude starting hub
        "route_coords": route_coords,
        "selected_suppliers": list(supplier_hubs.keys()),
        "excluded_suppliers": excluded_suppliers,
        "baseline_distance_km": round(baseline_distance, 1),
        "optimized_distance_km": round(optimized_distance, 1),
        "baseline_cost_usd": round(baseline_cost, 2),
        "optimized_cost_usd": round(optimized_cost, 2),
        "baseline_co2e_kg": round(baseline_co2e, 2),
        "optimized_co2e_kg": round(optimized_co2e, 2),
        "cost_savings_pct": round(cost_savings_pct, 1),
        "co2e_savings_pct": round(co2e_savings_pct, 1),
        "dispatch_manifest": dispatch_manifest,
    }


if __name__ == "__main__":
    print("Running optimizer smoke tests...")

    # Test smart warehouse monitor
    monitor_result = run_smart_warehouse_monitor()
    assert "summary" in monitor_result
    assert "branches" in monitor_result
    assert "sku_alerts" in monitor_result
    print(f"[PASS] run_smart_warehouse_monitor: {monitor_result['summary']}")

    # Test sensor event ingestion
    sensor_result = ingest_warehouse_sensor_event("Scranton", "DM-A4-COPY", -50, "RFID-TEST-01", "Test depletion")
    assert sensor_result["success"]
    print(f"[PASS] ingest_warehouse_sensor_event: {sensor_result['alert_status']}")

    # Test route optimization
    route_result = optimize_delivery_route("Scranton", "New York", mode="balanced")
    assert "recommended_path" in route_result
    assert len(route_result["recommended_path"]) > 0
    print(f"[PASS] optimize_delivery_route: {route_result['rationale']}")

    # Test distribution plan
    dist_result = optimize_distribution_plan(priority="balanced")
    assert "stops" in dist_result
    print(f"[PASS] optimize_distribution_plan: {len(dist_result['stops'])} stops")

    print("\n[SUCCESS] All optimizer smoke tests passed!")