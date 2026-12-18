"""Inventory Predictor backend for Dunder Mifflin Supply Chain."""

import pandas as pd
import numpy as np
from datetime import date, timedelta
from typing import Optional, List, Tuple
from scipy import stats

import json
import math
from datetime import datetime
from typing import Dict, Any
from .db import get_connection, init_db, LOCATION_COORDS, append_audit_event
from .packages import get_reliable_incoming_for_inventory
from .suppliers import get_supplier_reliability_params, get_dual_sourcing_allocation, get_supplier_scorecard

# Ensure DB is initialized
init_db()


def load_inventory() -> pd.DataFrame:
    """Load current inventory levels."""
    with get_connection() as conn:
        df = pd.read_sql("SELECT * FROM inventory", conn)
    return df


def load_usage_history() -> pd.DataFrame:
    """Load inventory usage history."""
    with get_connection() as conn:
        df = pd.read_sql("SELECT * FROM inventory_usage ORDER BY date", conn)
    return df


def load_shipment_manifest() -> pd.DataFrame:
    """Load shipment manifest with shipment details joined."""
    with get_connection() as conn:
        df = pd.read_sql("""
            SELECT sm.*, s.status as shipment_status
            FROM shipment_manifest sm
            JOIN shipments s ON sm.shipment_id = s.id
        """, conn)
    return df


def get_stock_adjustments() -> pd.DataFrame:
    """Load stock adjustments audit trail."""
    with get_connection() as conn:
        df = pd.read_sql("SELECT * FROM stock_adjustments ORDER BY timestamp DESC", conn)
    return df


def _calculate_burn_rate(usage_df: pd.DataFrame, branch: str, sku: str, window: int = 14) -> float:
    """
    Calculate daily burn rate using weighted moving average + linear trend slope.
    Clamped to a positive floor of 0.1.
    """
    sku_usage = usage_df[
        (usage_df["branch"] == branch) & (usage_df["sku"] == sku)
    ].copy()

    if sku_usage.empty:
        return 0.1

    # Sort by date
    sku_usage = sku_usage.sort_values("date")
    units = sku_usage["units_used"].values

    if len(units) < 2:
        return max(0.1, float(units[0]) if len(units) > 0 else 0.1)

    # Use last `window` days
    recent_units = units[-window:]

    # Weighted moving average (more weight to recent days)
    weights = np.linspace(0.5, 1.5, len(recent_units))
    wma = np.average(recent_units, weights=weights)

    # Linear trend slope
    x = np.arange(len(recent_units))
    slope = np.polyfit(x, recent_units, 1)[0]

    # Combine: 70% WMA + 30% trend projection (1 day ahead)
    burn_rate = 0.7 * wma + 0.3 * (recent_units[-1] + slope)

    # Clamp to positive floor
    return max(0.1, burn_rate)


def predict_inventory_shortages(horizon_days: int = 14) -> pd.DataFrame:
    """
    Predict inventory shortages for all SKUs across all branches.
    Returns DataFrame with risk assessment and shortage details.
    """
    inventory_df = load_inventory()
    usage_df = load_usage_history()
    manifest_df = load_shipment_manifest()

    results = []

    for _, inv_row in inventory_df.iterrows():
        branch = inv_row["branch"]
        sku = inv_row["sku"]
        stock = inv_row["stock_on_hand"]
        safety_stock = inv_row["safety_stock"]
        lead_time = inv_row["lead_time_days"]

        # Calculate burn rate
        burn_rate = _calculate_burn_rate(usage_df, branch, sku)

        # Get incoming shipments for this branch/SKU
        incoming = manifest_df[
            (manifest_df["branch"] == branch) &
            (manifest_df["sku"] == sku) &
            (manifest_df["received_to_inventory"] == 0)
        ].copy()

        # Join with shipment status
        reliable_incoming = 0
        risky_shipments = []

        for _, mf_row in incoming.iterrows():
            shipment_status = mf_row["shipment_status"]
            if shipment_status in ["In Transit", "Pending", "Dispatched"]:
                reliable_incoming += mf_row["quantity"]
            elif shipment_status in ["Missing", "Delayed"]:
                risky_shipments.append({
                    "shipment_id": mf_row["shipment_id"],
                    "quantity": mf_row["quantity"],
                    "status": shipment_status
                })

        # Project stock over horizon
        total_available = stock + reliable_incoming
        days_until_stockout = total_available / burn_rate if burn_rate > 0 else float('inf')
        projected_shortage_date = date.today() + timedelta(days=int(days_until_stockout))

        # Determine risk level
        if days_until_stockout <= lead_time:
            risk_level = "Critical"
        elif days_until_stockout <= lead_time + 7:
            risk_level = "Warning"
        else:
            risk_level = "Healthy"

        # Build shortage reason
        shortage_reason = ""
        if risk_level in ["Critical", "Warning"]:
            if risky_shipments:
                risky_ids = ", ".join([f"{rs['shipment_id']} ({rs['status']})" for rs in risky_shipments])
                shortage_reason = f"At-risk shipment(s) {risky_ids} leave {branch} below safety buffer"
            elif days_until_stockout <= lead_time:
                shortage_reason = f"Current stock ({stock}) + reliable incoming ({reliable_incoming}) insufficient for lead time ({lead_time}d)"
            else:
                shortage_reason = f"Projected stockout in {int(days_until_stockout)} days, within reorder window"

        # Recommended reorder quantity: cover lead time + safety stock - current - reliable incoming
        recommended_reorder = max(0, int(np.ceil(
            burn_rate * lead_time + safety_stock - stock - reliable_incoming
        )))

        results.append({
            "branch": branch,
            "sku": sku,
            "item_name": inv_row["item_name"],
            "category": inv_row["category"],
            "stock_on_hand": stock,
            "safety_stock": safety_stock,
            "lead_time_days": lead_time,
            "avg_daily_usage": inv_row["avg_daily_usage"],
            "burn_rate": round(burn_rate, 2),
            "reliable_incoming": reliable_incoming,
            "risky_shipments": risky_shipments,
            "days_until_stockout": round(days_until_stockout, 1) if days_until_stockout != float('inf') else None,
            "projected_shortage_date": projected_shortage_date.isoformat() if days_until_stockout != float('inf') else None,
            "risk_level": risk_level,
            "shortage_reason": shortage_reason,
            "recommended_reorder_qty": recommended_reorder,
            "primary_supplier": inv_row["primary_supplier"],
            "unit_cost": inv_row["unit_cost"],
        })

    return pd.DataFrame(results)


def get_inventory_kpis(forecast_df: pd.DataFrame) -> dict:
    """Calculate inventory KPIs from forecast DataFrame."""
    total_skus = len(forecast_df)
    critical = int((forecast_df["risk_level"] == "Critical").sum())
    warning = int((forecast_df["risk_level"] == "Warning").sum())
    healthy = int((forecast_df["risk_level"] == "Healthy").sum())
    total_reorder_value = (forecast_df["recommended_reorder_qty"] * forecast_df["unit_cost"]).sum()

    return {
        "total_skus": total_skus,
        "critical_count": critical,
        "warning_count": warning,
        "healthy_count": healthy,
        "total_reorder_value": round(total_reorder_value, 2),
    }


def get_stock_projection(branch: str, sku: str, horizon_days: int = 21) -> pd.DataFrame:
    """Get day-by-day stock projection for a specific branch/SKU."""
    inventory_df = load_inventory()
    usage_df = load_usage_history()
    manifest_df = load_shipment_manifest()

    inv_row = inventory_df[(inventory_df["branch"] == branch) & (inventory_df["sku"] == sku)]
    if inv_row.empty:
        return pd.DataFrame()

    inv_row = inv_row.iloc[0]
    stock = inv_row["stock_on_hand"]
    burn_rate = _calculate_burn_rate(usage_df, branch, sku)

    # Get incoming shipments with dates (using due_date as estimated arrival)
    incoming = manifest_df[
        (manifest_df["branch"] == branch) &
        (manifest_df["sku"] == sku) &
        (manifest_df["received_to_inventory"] == 0)
    ].copy()

    # Build projection
    projections = []
    current_stock = stock

    for day in range(horizon_days + 1):
        proj_date = date.today() + timedelta(days=day)

        # Add incoming shipments due on this day
        day_incoming = 0
        for _, mf_row in incoming.iterrows():
            # Simplified: assume shipments arrive on their due_date
            # In reality, we'd need estimated arrival dates
            pass

        projections.append({
            "date": proj_date.isoformat(),
            "day": day,
            "projected_stock": round(current_stock, 1),
            "daily_consumption": round(burn_rate, 1),
        })

        current_stock -= burn_rate

    return pd.DataFrame(projections)


def get_restock_recommendations(forecast_df: pd.DataFrame) -> pd.DataFrame:
    """Get restock recommendations for Critical and Warning items."""
    recs = forecast_df[forecast_df["risk_level"].isin(["Critical", "Warning"])].copy()
    recs = recs[recs["recommended_reorder_qty"] > 0].copy()

    if recs.empty:
        return pd.DataFrame(columns=[
            "branch", "sku", "item_name", "risk_level", "recommended_reorder_qty",
            "estimated_cost", "primary_supplier", "shortage_reason"
        ])

    recs["estimated_cost"] = recs["recommended_reorder_qty"] * recs["unit_cost"]
    return recs[[
        "branch", "sku", "item_name", "risk_level", "recommended_reorder_qty",
        "estimated_cost", "primary_supplier", "shortage_reason"
    ]].sort_values(["risk_level", "branch", "sku"]).reset_index(drop=True)


def filter_inventory(forecast_df: pd.DataFrame, risk_level: Optional[str] = None,
                     branch: Optional[str] = None, search: Optional[str] = None) -> pd.DataFrame:
    """Filter forecast DataFrame by risk level, branch, and/or search term."""
    result = forecast_df.copy()

    if risk_level and risk_level != "All":
        result = result[result["risk_level"] == risk_level]

    if branch and branch != "All":
        result = result[result["branch"] == branch]

    if search:
        search_lower = search.lower()
        mask = (
            result["sku"].str.lower().str.contains(search_lower) |
            result["item_name"].str.lower().str.contains(search_lower) |
            result["category"].str.lower().str.contains(search_lower)
        )
        result = result[mask]

    return result.reset_index(drop=True)


def adjust_stock(branch: str, sku: str, delta: int, reason: str) -> bool:
    """
    Adjust stock level and record in stock_adjustments.
    delta can be positive (receipt) or negative (consumption/adjustment).
    """
    with get_connection() as conn:
        cursor = conn.execute(
            "SELECT stock_on_hand FROM inventory WHERE branch = ? AND sku = ?",
            (branch, sku)
        )
        row = cursor.fetchone()
        if not row:
            return False

        new_stock = row["stock_on_hand"] + delta
        if new_stock < 0:
            return False

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        conn.execute(
            "UPDATE inventory SET stock_on_hand = ?, last_updated = ? WHERE branch = ? AND sku = ?",
            (new_stock, now_str, branch, sku)
        )

        conn.execute("""
            INSERT INTO stock_adjustments (timestamp, branch, sku, delta, reason, reference_type, reference_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (now_str, branch, sku, delta, reason, "manual", None))

        conn.commit()
    return True


def create_restock_shipment(branch: str, sku: str, qty: int, supplier: str) -> str:
    """
    Create a restock shipment and link it in shipment_manifest.
    Returns the new shipment ID.
    """
    from .shipments import add_shipment

    # Reverted CP2 static supplier/fixed lead-time assumption ahead of CP3 Supplier Scorecard
    # TODO(CP3): Replace with dynamic supplier origin lookup from Supplier Scorecard (OTIF, lead-time variance, cargo integrity)
    origin = "Philadelphia"  # Temporary fallback stub

    # Reverted CP2 fixed 7-day lead-time default ahead of CP3 Supplier Scorecard
    # TODO(CP3): Replace with supplier-specific lead-time from Scorecard (validated delivery performance)
    due_date = (date.today() + timedelta(days=7)).isoformat()  # Temporary fallback stub

    # Create the shipment
    shipment_id = add_shipment(supplier, origin, branch, due_date)

    # Link in shipment_manifest
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO shipment_manifest (shipment_id, branch, sku, quantity, received_to_inventory)
            VALUES (?, ?, ?, ?, 0)
        """, (shipment_id, branch, sku, qty))
        conn.commit()

    return shipment_id


def sync_delivered_shipments() -> int:
    """
    Idempotent sync: find Delivered shipments with received_to_inventory=0,
    add quantities to inventory, log adjustments, mark as received.
    Returns number of shipments processed.
    """
    with get_connection() as conn:
        # Find delivered but not yet received
        cursor = conn.execute("""
            SELECT sm.shipment_id, sm.branch, sm.sku, sm.quantity, s.status
            FROM shipment_manifest sm
            JOIN shipments s ON sm.shipment_id = s.id
            WHERE sm.received_to_inventory = 0 AND s.status = 'Delivered'
        """)
        to_process = cursor.fetchall()

        processed = 0
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for row in to_process:
            shipment_id, branch, sku, quantity, _ = row

            # Add to inventory
            conn.execute("""
                UPDATE inventory
                SET stock_on_hand = stock_on_hand + ?, last_updated = ?
                WHERE branch = ? AND sku = ?
            """, (quantity, now_str, branch, sku))

            # Log adjustment
            conn.execute("""
                INSERT INTO stock_adjustments (timestamp, branch, sku, delta, reason, reference_type, reference_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (now_str, branch, sku, quantity, f"Received shipment {shipment_id}", "shipment_receipt", shipment_id))

            # Mark as received
            conn.execute("""
                UPDATE shipment_manifest
                SET received_to_inventory = 1
                WHERE shipment_id = ? AND branch = ? AND sku = ?
            """, (shipment_id, branch, sku))

            processed += 1

        conn.commit()

    return processed


def simulate_usage_day() -> dict:
    """
    Simulate one day of consumption across all SKUs.
    Updates inventory and inventory_usage tables.
    Returns summary of changes.
    """
    inventory_df = load_inventory()
    usage_df = load_usage_history()
    today_str = date.today().isoformat()

    changes = []

    with get_connection() as conn:
        for _, inv_row in inventory_df.iterrows():
            branch = inv_row["branch"]
            sku = inv_row["sku"]
            current_stock = inv_row["stock_on_hand"]

            # Calculate burn rate
            burn_rate = _calculate_burn_rate(usage_df, branch, sku)
            # Add some randomness
            units_used = max(1, int(round(burn_rate * random.uniform(0.8, 1.2))))

            # Don't consume more than we have
            units_used = min(units_used, current_stock)

            if units_used > 0:
                new_stock = current_stock - units_used

                # Update inventory
                conn.execute("""
                    UPDATE inventory SET stock_on_hand = ?, last_updated = ?
                    WHERE branch = ? AND sku = ?
                """, (new_stock, today_str, branch, sku))

                # Record usage
                conn.execute("""
                    INSERT INTO inventory_usage (date, branch, sku, units_used)
                    VALUES (?, ?, ?, ?)
                """, (today_str, branch, sku, units_used))

                # Log adjustment
                conn.execute("""
                    INSERT INTO stock_adjustments (timestamp, branch, sku, delta, reason, reference_type, reference_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), branch, sku,
                      -units_used, f"Daily consumption simulation", "simulation", None))

                changes.append({
                    "branch": branch,
                    "sku": sku,
                    "units_used": units_used,
                    "new_stock": new_stock
                })

        conn.commit()

    return {
        "date": today_str,
        "skus_updated": len(changes),
        "total_units_consumed": sum(c["units_used"] for c in changes),
        "changes": changes
    }


# ============================================================
# NEW: Advanced Inventory Metrics & Statistical Anomaly Detection
# ============================================================

def compute_advanced_inventory_metrics(
    sku: str,
    branch: str,
    lead_time_mean: Optional[float] = None,  # CP3: Use supplier-specific if None
    lead_time_std: Optional[float] = None,   # CP3: Use supplier-specific if None
    service_level: float = 0.95
) -> dict:
    """
    Compute advanced inventory metrics with variance decomposition.

    Returns:
        dict with:
        - inventory_position: on_hand + reliable_on_order - allocated (deducting stolen/missing)
        - safety_stock: Combined SS = Z * sqrt(L * sigma_d^2 + d^2 * sigma_L^2)
        - reorder_point: ROP = (d * L) + SS
        - demand_variance_pct: % of total variance from demand
        - lead_time_variance_pct: % of total variance from lead time
        - wape: Weighted Absolute Percentage Error
        - mae: Mean Absolute Error
        - is_intermittent: ADI > 1.32 flag
        - adi: Average Demand Interval
        - cv2: Coefficient of variation squared
    """
    # CP3: Fetch live supplier reliability parameters from Scorecard
    reliability_params = get_supplier_reliability_params(sku)

    # Use provided values or fall back to supplier-specific defaults, then to hardcoded fallbacks
    L = lead_time_mean if lead_time_mean is not None else reliability_params.get("mean_lead_days", 7.0)
    sigma_L = lead_time_std if lead_time_std is not None else reliability_params.get("std_lead_days", 2.0)

    with get_connection() as conn:
        inv_row = conn.execute("""
            SELECT * FROM inventory WHERE branch = ? AND sku = ?
        """, (branch, sku)).fetchone()

    if not inv_row:
        return {"error": f"SKU {sku} not found at branch {branch}"}

    # Load usage history for this SKU/branch
    usage_df = load_usage_history()
    sku_usage = usage_df[
        (usage_df["branch"] == branch) & (usage_df["sku"] == sku)
    ].copy().sort_values("date")

    if sku_usage.empty:
        return {"error": f"No usage history for {sku} at {branch}"}

    units = sku_usage["units_used"].values
    dates = pd.to_datetime(sku_usage["date"]).values

    # Demand statistics
    d = np.mean(units)  # Average daily demand
    sigma_d = np.std(units, ddof=1) if len(units) > 1 else 0.0

    # Z-score for service level
    Z = stats.norm.ppf(service_level)

    # Combined Safety Stock: SS = Z * sqrt(L * sigma_d^2 + d^2 * sigma_L^2)
    variance_demand = L * (sigma_d ** 2)
    variance_leadtime = (d ** 2) * (sigma_L ** 2)
    total_variance = variance_demand + variance_leadtime

    safety_stock = Z * np.sqrt(total_variance) if total_variance > 0 else 0.0
    reorder_point = (d * L) + safety_stock

    # Variance decomposition percentages
    if total_variance > 0:
        demand_variance_pct = (variance_demand / total_variance) * 100
        lead_time_variance_pct = (variance_leadtime / total_variance) * 100
    else:
        demand_variance_pct = 50.0
        lead_time_variance_pct = 50.0

    # Inventory Position: on_hand + reliable_on_order - allocated
    # Deduct stolen/missing packages from reliable_on_order
    reliable_on_order = get_reliable_incoming_for_inventory(branch, sku)
    on_hand = inv_row["stock_on_hand"]
    allocated = 0  # Could be extended for reserved stock

    inventory_position = on_hand + reliable_on_order - allocated

    # Forecast accuracy metrics (WAPE, MAE)
    # Use burn rate as forecast, compare to actual
    burn_rate = _calculate_burn_rate(usage_df, branch, sku)
    # Simple forecast: constant burn_rate
    forecast = np.full_like(units, burn_rate)
    actual = units

    mae = np.mean(np.abs(actual - forecast))
    wape = np.sum(np.abs(actual - forecast)) / np.sum(np.abs(actual)) if np.sum(np.abs(actual)) > 0 else 0.0

    # Intermittent demand detection (ADI - Average Demand Interval)
    non_zero_demand = actual[actual > 0]
    if len(non_zero_demand) > 1:
        # Calculate intervals between non-zero demands
        non_zero_indices = np.where(actual > 0)[0]
        intervals = np.diff(non_zero_indices)
        adi = np.mean(intervals)
    else:
        adi = len(actual)  # Only one or zero non-zero demands

    is_intermittent = adi > 1.32

    # Coefficient of variation squared
    cv2 = (sigma_d / d) ** 2 if d > 0 else 0.0

    return {
        "sku": sku,
        "branch": branch,
        "inventory_position": round(inventory_position, 1),
        "on_hand": on_hand,
        "reliable_on_order": reliable_on_order,
        "allocated": allocated,
        "safety_stock": round(safety_stock, 1),
        "reorder_point": round(reorder_point, 1),
        "avg_daily_demand": round(d, 2),
        "demand_std": round(sigma_d, 2),
        "lead_time_mean": L,
        "lead_time_std": sigma_L,
        "service_level": service_level,
        "z_score": round(Z, 3),
        "demand_variance_pct": round(demand_variance_pct, 1),
        "lead_time_variance_pct": round(lead_time_variance_pct, 1),
        "wape": round(wape, 4),
        "mae": round(mae, 2),
        "is_intermittent": is_intermittent,
        "adi": round(adi, 2),
        "cv2": round(cv2, 4),
        "units_analyzed": len(units)
    }


def get_sawtooth_series(sku: str, branch: str, horizon_days: int = 21) -> dict:
    """
    Return discrete step points for Plotly line_shape='hv' plotting.
    Includes ROP, safety stock, and lead-time window coordinates.
    """
    with get_connection() as conn:
        inv_row = conn.execute("""
            SELECT * FROM inventory WHERE branch = ? AND sku = ?
        """, (branch, sku)).fetchone()

    if not inv_row:
        return {"error": f"SKU {sku} not found at branch {branch}"}

    # Get advanced metrics for ROP and safety stock
    metrics = compute_advanced_inventory_metrics(sku, branch)
    if "error" in metrics:
        return metrics

    safety_stock = metrics["safety_stock"]
    reorder_point = metrics["reorder_point"]
    avg_daily_demand = metrics["avg_daily_demand"]
    lead_time_mean = metrics["lead_time_mean"]

    # Current stock
    current_stock = inv_row["stock_on_hand"]

    # Get reliable incoming (excluding stolen)
    reliable_incoming = get_reliable_incoming_for_inventory(branch, sku)

    # Build sawtooth projection
    # Each day: stock decreases by demand, then jumps up when shipment arrives
    projections = []
    stock = current_stock

    # Get incoming shipments with estimated arrival dates
    manifest_df = load_shipment_manifest()
    incoming = manifest_df[
        (manifest_df["branch"] == branch) &
        (manifest_df["sku"] == sku) &
        (manifest_df["received_to_inventory"] == 0)
    ].copy()

    # Estimate arrival dates based on shipment status
    from .shipments import load_shipments
    shipments_df = load_shipments()

    arrival_schedule = {}  # day -> quantity arriving
    for _, mf_row in incoming.iterrows():
        shp_row = shipments_df[shipments_df["id"] == mf_row["shipment_id"]]
        if not shp_row.empty:
            shp = shp_row.iloc[0]
            # Estimate days until arrival based on status
            if shp["status"] == "In Transit":
                est_days = max(1, int(lead_time_mean * 0.5))  # halfway through lead time
            elif shp["status"] == "Delayed":
                est_days = int(lead_time_mean * 1.5)
            else:
                est_days = int(lead_time_mean)
            arrival_day = min(est_days, horizon_days)
            arrival_schedule[arrival_day] = arrival_schedule.get(arrival_day, 0) + mf_row["quantity"]

    for day in range(horizon_days + 1):
        # Record stock at start of day
        projections.append({
            "day": day,
            "date": (date.today() + timedelta(days=day)).isoformat(),
            "stock": round(stock, 1),
            "event": "receipt" if day in arrival_schedule else "consumption"
        })

        # Apply receipt at start of day (if any)
        if day in arrival_schedule:
            stock += arrival_schedule[day]

        # Consume during day
        stock -= avg_daily_demand

    # Lead time window coordinates (for shading)
    lead_time_window = {
        "start_day": 0,
        "end_day": int(np.ceil(lead_time_mean)),
        "rop": reorder_point,
        "safety_stock": safety_stock
    }

    return {
        "sku": sku,
        "branch": branch,
        "series": projections,
        "rop": round(reorder_point, 1),
        "safety_stock": round(safety_stock, 1),
        "current_stock": current_stock,
        "lead_time_window": lead_time_window,
        "avg_daily_demand": round(avg_daily_demand, 2)
    }


def flag_eta_anomalies(shipment_ids: Optional[List[str]] = None, z_threshold: float = 3.0) -> pd.DataFrame:
    """
    Rolling Z-score (|z| > 3) ETA/delay anomaly flagging on shipments.
    Returns DataFrame with flagged shipments.
    """
    from .shipments import load_shipments, get_shipment_history

    shipments_df = load_shipments()
    if shipment_ids:
        shipments_df = shipments_df[shipments_df["id"].isin(shipment_ids)]

    # Only In Transit and Delayed shipments
    active = shipments_df[shipments_df["status"].isin(["In Transit", "Delayed"])]

    anomalies = []

    for _, shp in active.iterrows():
        shipment_id = shp["id"]

        # Get event history for this shipment
        history = get_shipment_history(shipment_id)
        if len(history) < 3:
            continue  # Need at least 3 events for rolling calculation

        # Calculate delay at each event (difference from original due date)
        due_date = pd.Timestamp(shp["due_date"])
        history = history.sort_values("timestamp")
        history["event_date"] = pd.to_datetime(history["timestamp"])
        history["delay_days"] = (history["event_date"] - due_date).dt.total_seconds() / 86400

        # Rolling Z-score on delay_days
        delays = history["delay_days"].values
        if len(delays) >= 3:
            # Use expanding window for rolling stats
            rolling_mean = pd.Series(delays).expanding().mean()
            rolling_std = pd.Series(delays).expanding().std()

            # Z-score for latest point
            latest_delay = delays[-1]
            mean_excl_latest = rolling_mean.iloc[-2] if len(rolling_mean) > 1 else delays[:-1].mean()
            std_excl_latest = rolling_std.iloc[-2] if len(rolling_std) > 1 else delays[:-1].std()

            if std_excl_latest > 0:
                z_score = (latest_delay - mean_excl_latest) / std_excl_latest
            else:
                z_score = 0.0

            if abs(z_score) > z_threshold:
                anomalies.append({
                    "shipment_id": shipment_id,
                    "origin": shp["from"],
                    "destination": shp["to"],
                    "current_status": shp["status"],
                    "current_delay_days": round(latest_delay, 1),
                    "z_score": round(z_score, 2),
                    "anomaly_type": "DELAY_SPIKE" if z_score > 0 else "EARLY_ARRIVAL",
                    "flagged_at": datetime.now().isoformat()
                })

    return pd.DataFrame(anomalies)




# ============================================================
# Day 2: Bulk B2B Replenishment (s, Q), Consolidation & Rebalancing
# ============================================================

def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _ensure_bulk_rules_seeded(conn=None) -> None:
    """Guarantees sku_bulk_rules and replenishment_policy have rows for all SKUs."""
    now = datetime.utcnow().isoformat() + "Z"

    def _seed(c):
        c.execute("""
            INSERT OR IGNORE INTO replenishment_policy
            (id, auto_replenish_enabled, auto_approve_limit_usd, prefer_interbranch_rebalance, consolidate_bulk_orders, updated_at)
            VALUES (1, 1, 5000.0, 1, 1, ?)
        """, (now,))
        skus = c.execute("SELECT sku, AVG(unit_cost) as avg_cost FROM inventory GROUP BY sku").fetchall()
        for row in skus:
            base = round(float(row["avg_cost"] or 10.0), 2)
            c.execute("""
                INSERT OR IGNORE INTO sku_bulk_rules
                (sku, pallet_size, moq_units, order_cost_usd, holding_cost_rate,
                 tier1_min, tier1_price, tier2_min, tier2_price, tier3_min, tier3_price)
                VALUES (?, 50, 100, 150.0, 0.20, 100, ?, 250, ?, 500, ?)
            """, (row["sku"], base, round(base * 0.92, 2), round(base * 0.85, 2)))

    if conn is not None:
        _seed(conn)
        return
    with get_connection() as own_conn:
        _seed(own_conn)
        own_conn.commit()


def get_replenishment_policy() -> Dict[str, Any]:
    """Return global (s, Q) auto-replenishment policy settings."""
    with get_connection() as conn:
        _ensure_bulk_rules_seeded(conn)
        conn.commit()
        row = conn.execute("SELECT * FROM replenishment_policy WHERE id = 1").fetchone()
        return dict(row)


def update_replenishment_policy(
    auto_replenish_enabled: Optional[int] = None,
    auto_approve_limit_usd: Optional[float] = None,
    prefer_interbranch_rebalance: Optional[int] = None,
    consolidate_bulk_orders: Optional[int] = None,
) -> Dict[str, Any]:
    """Update global auto-replenishment policy atomically and log to audit_log."""
    now = datetime.utcnow().isoformat() + "Z"
    with get_connection() as conn:
        _ensure_bulk_rules_seeded(conn)
        curr = dict(conn.execute("SELECT * FROM replenishment_policy WHERE id = 1").fetchone())
        new_vals = {
            "auto_replenish_enabled": int(curr["auto_replenish_enabled"] if auto_replenish_enabled is None else auto_replenish_enabled),
            "auto_approve_limit_usd": float(curr["auto_approve_limit_usd"] if auto_approve_limit_usd is None else auto_approve_limit_usd),
            "prefer_interbranch_rebalance": int(curr["prefer_interbranch_rebalance"] if prefer_interbranch_rebalance is None else prefer_interbranch_rebalance),
            "consolidate_bulk_orders": int(curr["consolidate_bulk_orders"] if consolidate_bulk_orders is None else consolidate_bulk_orders),
        }
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute("""
                UPDATE replenishment_policy
                SET auto_replenish_enabled = ?, auto_approve_limit_usd = ?,
                    prefer_interbranch_rebalance = ?, consolidate_bulk_orders = ?, updated_at = ?
                WHERE id = 1
            """, (
                new_vals["auto_replenish_enabled"],
                new_vals["auto_approve_limit_usd"],
                new_vals["prefer_interbranch_rebalance"],
                new_vals["consolidate_bulk_orders"],
                now,
            ))
            append_audit_event("replenishment_policy", "policy_1", json.dumps(new_vals), "operator", conn=conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return get_replenishment_policy()


def _price_for_qty(rule: dict, qty: int) -> Tuple[float, str]:
    if qty >= rule["tier3_min"]:
        return float(rule["tier3_price"]), "Tier 3 (500+)"
    if qty >= rule["tier2_min"]:
        return float(rule["tier2_price"]), "Tier 2 (250+)"
    return float(rule["tier1_price"]), "Tier 1 (100+)"


def calculate_bulk_order_plan(branch: str, sku: str) -> Dict[str, Any]:
    """
    Compute B2B bulk replenishment plan for (branch, sku):
    EOQ = sqrt(2*D*S/H), MOQ enforcement, 50-unit pallet multiples,
    3-tier volume price breaks, and >45-day overstock warning.
    """
    with get_connection() as conn:
        _ensure_bulk_rules_seeded(conn)
        conn.commit()
        inv = conn.execute("SELECT * FROM inventory WHERE branch = ? AND sku = ?", (branch, sku)).fetchone()
        rule_row = conn.execute("SELECT * FROM sku_bulk_rules WHERE sku = ?", (sku,)).fetchone()

    if not inv or not rule_row:
        return {"error": f"No inventory or bulk rule for {branch}/{sku}"}

    rule = dict(rule_row)
    metrics = compute_advanced_inventory_metrics(sku, branch)
    if "error" in metrics:
        return metrics

    daily_demand = max(0.1, float(metrics["avg_daily_demand"]))
    annual_demand = daily_demand * 365.0
    order_cost = float(rule["order_cost_usd"])
    holding_cost = max(0.01, float(rule["tier1_price"]) * float(rule["holding_cost_rate"]))
    eoq_raw = math.sqrt((2.0 * annual_demand * order_cost) / holding_cost)

    ip = float(metrics["inventory_position"])
    rop = float(metrics["reorder_point"])
    deficit = max(0.0, rop - ip)
    pallet_size = int(rule["pallet_size"]) or 50
    moq = int(rule["moq_units"]) or 100

    base_qty = max(eoq_raw, moq, deficit)
    recommended_units = int(math.ceil(base_qty / pallet_size) * pallet_size)
    pallets = recommended_units // pallet_size

    unit_price, tier_label = _price_for_qty(rule, recommended_units)
    base_price = float(rule["tier1_price"])
    total_cost = round(recommended_units * unit_price, 2)
    tier_savings = round(recommended_units * (base_price - unit_price), 2)

    projected_days_cover = round((ip + recommended_units) / daily_demand, 1)
    overstock_warning = projected_days_cover > 45.0

    # CP3: Enrich with dual-sourcing split and supplier trust warnings
    dual_sourcing = get_dual_sourcing_allocation(sku, recommended_units)

    # Fetch supplier trust tier warnings
    primary_supplier_id = dual_sourcing.get("primary_supplier_id")
    secondary_supplier_id = dual_sourcing.get("secondary_supplier_id")

    supplier_trust_warnings = []
    if primary_supplier_id:
        primary_score = get_supplier_scorecard(primary_supplier_id)
        if primary_score and primary_score.get("trust_tier") == "RESTRICTED":
            supplier_trust_warnings.append(f"Primary supplier {primary_score['supplier_name']} is RESTRICTED (compliance failure)")
        elif primary_score and primary_score.get("trust_tier") == "AT_RISK":
            supplier_trust_warnings.append(f"Primary supplier {primary_score['supplier_name']} is AT_RISK (monitor closely)")

    if secondary_supplier_id:
        secondary_score = get_supplier_scorecard(secondary_supplier_id)
        if secondary_score and secondary_score.get("trust_tier") == "RESTRICTED":
            supplier_trust_warnings.append(f"Secondary supplier {secondary_score['supplier_name']} is RESTRICTED (compliance failure)")

    return {
        "branch": branch,
        "sku": sku,
        "item_name": inv["item_name"],
        "primary_supplier": inv["primary_supplier"],
        "inventory_position": round(ip, 1),
        "reorder_point": round(rop, 1),
        "needs_reorder": ip <= rop,
        "eoq_units": round(eoq_raw, 1),
        "moq_units": moq,
        "pallet_size": pallet_size,
        "recommended_units": recommended_units,
        "pallets": pallets,
        "tier_applied": tier_label,
        "unit_price_usd": unit_price,
        "base_unit_price_usd": base_price,
        "total_cost_usd": total_cost,
        "tier_savings_usd": tier_savings,
        "projected_days_of_cover": projected_days_cover,
        "overstock_warning": overstock_warning,
        "dual_sourcing_split": dual_sourcing,
        "supplier_trust_warnings": supplier_trust_warnings,
        "tiers": [
            {"tier": "Tier 1", "min_units": rule["tier1_min"], "unit_price": rule["tier1_price"]},
            {"tier": "Tier 2", "min_units": rule["tier2_min"], "unit_price": rule["tier2_price"]},
            {"tier": "Tier 3", "min_units": rule["tier3_min"], "unit_price": rule["tier3_price"]},
        ],
    }


def consolidate_bulk_orders(sku: Optional[str] = None, distance_km: float = 250.0) -> List[Dict[str, Any]]:
    """
    Pools branches at/below ROP (or within 3 days of ROP) per SKU into consolidated
    bulk truckload POs, upgrading LTL (218 g CO2e/t-km) -> Truckload (93 g CO2e/t-km).
    """
    with get_connection() as conn:
        _ensure_bulk_rules_seeded(conn)
        conn.commit()
        if sku:
            inv_rows = conn.execute("SELECT branch, sku FROM inventory WHERE sku = ?", (sku,)).fetchall()
        else:
            inv_rows = conn.execute("SELECT branch, sku FROM inventory").fetchall()
        rules = {r["sku"]: dict(r) for r in conn.execute("SELECT * FROM sku_bulk_rules").fetchall()}

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in inv_rows:
        plan = calculate_bulk_order_plan(row["branch"], row["sku"])
        if "error" in plan:
            continue
        metrics = compute_advanced_inventory_metrics(row["sku"], row["branch"])
        daily = max(0.1, float(metrics["avg_daily_demand"]))
        days_above_rop = (plan["inventory_position"] - plan["reorder_point"]) / daily
        if plan["needs_reorder"] or days_above_rop <= 3.0:
            grouped.setdefault(row["sku"], []).append(plan)

    consolidated: List[Dict[str, Any]] = []
    for s_key, plans in grouped.items():
        rule = rules[s_key]
        pallet_size = int(rule["pallet_size"]) or 50
        allocations: Dict[str, int] = {}
        standalone_cost = 0.0
        for p in plans:
            allocations[p["branch"]] = p["recommended_units"]
            standalone_cost += p["total_cost_usd"]

        total_units = sum(allocations.values())
        total_units = int(math.ceil(max(total_units, rule["moq_units"]) / pallet_size) * pallet_size)
        pallets = total_units // pallet_size
        unit_price, tier_label = _price_for_qty(rule, total_units)
        total_cost = round(total_units * unit_price, 2)
        cost_savings = round(max(0.0, standalone_cost - total_cost), 2)

        weight_tonnes = (total_units * 20.0) / 1000.0
        co2e_ltl_kg = round(218.0 * weight_tonnes * distance_km / 1000.0, 2)
        co2e_ftl_kg = round(93.0 * weight_tonnes * distance_km / 1000.0, 2)
        is_consolidated = len(plans) >= 2 or total_units >= 200
        transport_mode = "Truckload Dry Van" if is_consolidated else "LTL Dry Van"
        co2e_saved_kg = round(co2e_ltl_kg - co2e_ftl_kg, 2) if is_consolidated else 0.0

        consolidated.append({
            "sku": s_key,
            "branches": list(allocations.keys()),
            "allocations": allocations,
            "total_units": total_units,
            "pallets": pallets,
            "tier_applied": tier_label,
            "unit_price_usd": unit_price,
            "total_cost_usd": total_cost,
            "cost_savings_usd": cost_savings,
            "transport_mode": transport_mode,
            "upgraded_from_ltl": is_consolidated,
            "co2e_ltl_kg": co2e_ltl_kg,
            "co2e_truckload_kg": co2e_ftl_kg,
            "co2e_saved_kg": co2e_saved_kg,
            "primary_supplier": plans[0]["primary_supplier"],
        })

    consolidated.sort(key=lambda x: x["co2e_saved_kg"], reverse=True)
    return consolidated


def _dispatch_bulk_order_shipment(conn, po_id: str, sku: str, allocations: Dict[str, int],
                                  supplier: str, now: str) -> str:
    """Create shipment + manifest + packages + telemetry inside an existing BEGIN IMMEDIATE tx."""
    existing_ids = [r["id"] for r in conn.execute("SELECT id FROM shipments").fetchall()]
    nums = [int(s.split("-")[1]) for s in existing_ids if "-" in s and s.split("-")[1].isdigit()]
    shipment_id = f"SHP-{(max(nums) + 1) if nums else 109}"

    # Reverted CP2 static supplier/fixed lead-time assumption ahead of CP3 Supplier Scorecard
    # TODO(CP3): Replace with dynamic supplier origin lookup from Supplier Scorecard (OTIF, lead-time variance, cargo integrity)
    origin = "Philadelphia"  # Temporary fallback stub

    primary_dest = max(allocations.items(), key=lambda kv: kv[1])[0]

    # Reverted CP2 fixed 5-day lead-time default ahead of CP3 Supplier Scorecard
    # TODO(CP3): Replace with supplier-specific lead-time from Scorecard (validated delivery performance)
    due_date = (date.today() + timedelta(days=5)).isoformat()  # Temporary fallback stub
    now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn.execute("""
        INSERT INTO shipments (id, supplier, origin, destination, current_location, due_date, status, last_updated)
        VALUES (?, ?, ?, ?, ?, ?, 'In Transit', ?)
    """, (shipment_id, supplier, origin, primary_dest, f"{origin} Depot", due_date, now_local))

    conn.execute("""
        INSERT INTO shipment_events (timestamp, shipment_id, status, location, note)
        VALUES (?, ?, 'In Transit', ?, ?)
    """, (now_local, shipment_id, f"{origin} Depot", f"Auto-dispatched bulk PO {po_id}"))

    for br, qty in allocations.items():
        conn.execute("""
            INSERT INTO shipment_manifest (shipment_id, branch, sku, quantity, received_to_inventory)
            VALUES (?, ?, ?, ?, 0)
        """, (shipment_id, br, sku, int(qty)))

    origin_lat, origin_lon = LOCATION_COORDS.get(origin, LOCATION_COORDS["Philadelphia"])
    inv_row = conn.execute("SELECT unit_cost FROM inventory WHERE sku = ? LIMIT 1", (sku,)).fetchone()
    unit_val = float(inv_row["unit_cost"]) if inv_row else 10.0

    total_units = sum(int(v) for v in allocations.values())
    pallets = max(1, total_units // 50)
    pkg_cols = {r["name"] for r in conn.execute("PRAGMA table_info(truck_packages)").fetchall()}
    has_pallet_gps = "pallet_lat" in pkg_cols and "pallet_lon" in pkg_cols

    for idx in range(1, pallets + 1):
        pkg_id = f"{shipment_id}-PLT-{idx:02d}"
        rfid = f"RFID-{shipment_id}-{idx:03d}"
        if has_pallet_gps:
            conn.execute("""
                INSERT INTO truck_packages
                (package_id, shipment_id, sku, units_per_box, weight_kg, unit_value_usd,
                 rfid_tag, expected_status, current_status, last_checkpoint, updated_at, pallet_lat, pallet_lon)
                VALUES (?, ?, ?, 50, 1000.0, ?, ?, 'LOADED', 'IN_TRANSIT', ?, ?, ?, ?)
            """, (pkg_id, shipment_id, sku, unit_val, rfid, f"{origin} Depot", now, origin_lat, origin_lon))
        else:
            conn.execute("""
                INSERT INTO truck_packages
                (package_id, shipment_id, sku, units_per_box, weight_kg, unit_value_usd,
                 rfid_tag, expected_status, current_status, last_checkpoint, updated_at)
                VALUES (?, ?, ?, 50, 1000.0, ?, ?, 'LOADED', 'IN_TRANSIT', ?, ?)
            """, (pkg_id, shipment_id, sku, unit_val, rfid, f"{origin} Depot", now))

    conn.execute("""
        INSERT INTO truck_telemetry
        (shipment_id, truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
         door_seal_status, gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at)
        VALUES (?, ?, ?, ?, ?, 65.0, 45.0, 'INTACT', 1, 0, 0.0, 0, ?)
    """, (shipment_id, f"TRK-{shipment_id[-3:]}", "Auto-Fleet Dispatch", origin_lat, origin_lon, now))

    conn.execute("UPDATE bulk_orders SET status = 'DISPATCHED', shipment_id = ? WHERE po_id = ?", (shipment_id, po_id))
    return shipment_id


def run_auto_replenishment_check() -> Dict[str, Any]:
    """
    Idempotent continuous-review (s, Q) bulk auto-replenishment engine.
    Checks open bulk_orders so consecutive cycles never duplicate POs.
    """
    policy = get_replenishment_policy()
    if not policy.get("auto_replenish_enabled"):
        return {"created_count": 0, "auto_dispatched": 0, "pending_approval": 0, "orders": []}

    limit_usd = float(policy.get("auto_approve_limit_usd", 5000.0))
    use_consolidation = bool(policy.get("consolidate_bulk_orders", 1))
    now = datetime.utcnow().isoformat() + "Z"
    today_str = date.today().isoformat()

    candidates = consolidate_bulk_orders() if use_consolidation else []
    if not use_consolidation:
        with get_connection() as conn:
            inv_rows = conn.execute("SELECT branch, sku FROM inventory").fetchall()
        for r in inv_rows:
            plan = calculate_bulk_order_plan(r["branch"], r["sku"])
            if "error" not in plan and plan["needs_reorder"]:
                candidates.append({
                    "sku": r["sku"],
                    "branches": [r["branch"]],
                    "allocations": {r["branch"]: plan["recommended_units"]},
                    "total_units": plan["recommended_units"],
                    "pallets": plan["pallets"],
                    "unit_price_usd": plan["unit_price_usd"],
                    "total_cost_usd": plan["total_cost_usd"],
                    "transport_mode": "LTL Dry Van" if plan["recommended_units"] < 200 else "Truckload Dry Van",
                    "primary_supplier": plan["primary_supplier"],
                })

    created_orders: List[Dict[str, Any]] = []
    auto_dispatched = 0
    pending_approval = 0

    with get_connection() as conn:
        open_pos = conn.execute("""
            SELECT po_id, sku, allocations_json, idempotency_key
            FROM bulk_orders
            WHERE status IN ('PENDING_APPROVAL', 'APPROVED', 'DISPATCHED', 'IN_TRANSIT')
        """).fetchall()

        covered_pairs = set()
        existing_keys = set()
        for op in open_pos:
            existing_keys.add(op["idempotency_key"])
            try:
                for br in json.loads(op["allocations_json"]).keys():
                    covered_pairs.add((br, op["sku"]))
            except Exception:
                pass

        for cand in candidates:
            s_key = cand["sku"]
            allocs = {br: qty for br, qty in cand["allocations"].items() if (br, s_key) not in covered_pairs}
            if not allocs:
                continue

            branches_sig = ",".join(sorted(allocs.keys()))
            idem_key = f"auto_po:{s_key}:{branches_sig}:{today_str}"
            if idem_key in existing_keys:
                continue

            total_units = sum(allocs.values())
            pallets = max(1, total_units // 50)
            unit_price = float(cand["unit_price_usd"])
            total_cost = round(total_units * unit_price, 2)
            po_count = conn.execute("SELECT COUNT(*) as cnt FROM bulk_orders").fetchone()["cnt"]
            po_id = f"PO-{1001 + po_count}"
            status = "DISPATCHED" if total_cost <= limit_usd else "PENDING_APPROVAL"

            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("""
                    INSERT INTO bulk_orders
                    (po_id, idempotency_key, sku, total_units, pallets, unit_price_usd, total_cost_usd,
                     transport_mode, allocations_json, triggered_by, status, shipment_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'AUTO_SQ_POLICY', ?, NULL, ?)
                """, (
                    po_id, idem_key, s_key, total_units, pallets, unit_price, total_cost,
                    cand["transport_mode"], json.dumps(allocs), status, now,
                ))

                shipment_id = None
                if status == "DISPATCHED":
                    shipment_id = _dispatch_bulk_order_shipment(
                        conn, po_id, s_key, allocs, cand["primary_supplier"], now
                    )
                    auto_dispatched += 1
                else:
                    pending_approval += 1

                diff = json.dumps({
                    "event": "AUTO_BULK_PO_CREATED",
                    "po_id": po_id,
                    "sku": s_key,
                    "total_units": total_units,
                    "total_cost_usd": total_cost,
                    "status": status,
                    "shipment_id": shipment_id,
                    "allocations": allocs,
                })
                append_audit_event("bulk_orders", po_id, diff, "auto_replenisher", conn=conn)
                conn.execute("""
                    INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                    VALUES (?, 'bulk_orders', ?, ?, ?)
                """, (f"outbox:{idem_key}", po_id, diff, now))
                conn.commit()

                for br in allocs.keys():
                    covered_pairs.add((br, s_key))
                existing_keys.add(idem_key)

                created_orders.append({
                    "po_id": po_id,
                    "sku": s_key,
                    "total_units": total_units,
                    "pallets": pallets,
                    "total_cost_usd": total_cost,
                    "status": status,
                    "shipment_id": shipment_id,
                    "allocations": allocs,
                })
            except Exception:
                conn.rollback()
                raise

    return {
        "created_count": len(created_orders),
        "auto_dispatched": auto_dispatched,
        "pending_approval": pending_approval,
        "orders": created_orders,
    }


def approve_bulk_order(po_id: str) -> Dict[str, Any]:
    """Atomically approve a PENDING_APPROVAL bulk order and dispatch its shipment."""
    now = datetime.utcnow().isoformat() + "Z"
    with get_connection() as conn:
        bo = conn.execute("SELECT * FROM bulk_orders WHERE po_id = ?", (po_id,)).fetchone()
        if not bo:
            return {"success": False, "error": f"Bulk order {po_id} not found"}
        if bo["status"] != "PENDING_APPROVAL":
            return {"success": False, "error": f"Bulk order {po_id} is already {bo['status']}"}

        allocs = json.loads(bo["allocations_json"])
        inv = conn.execute("SELECT primary_supplier FROM inventory WHERE sku = ? LIMIT 1", (bo["sku"],)).fetchone()
        supplier = inv["primary_supplier"] if inv else "Prince Family Paper"

        conn.execute("BEGIN IMMEDIATE;")
        try:
            shipment_id = _dispatch_bulk_order_shipment(conn, po_id, bo["sku"], allocs, supplier, now)
            diff = json.dumps({
                "event": "BULK_PO_APPROVED",
                "po_id": po_id,
                "shipment_id": shipment_id,
                "total_units": bo["total_units"],
                "total_cost_usd": bo["total_cost_usd"],
            })
            append_audit_event("bulk_orders", po_id, diff, "manager_approval", conn=conn)
            conn.execute("""
                INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                VALUES (?, 'bulk_orders', ?, ?, ?)
            """, (f"approve:{po_id}", po_id, diff, now))
            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": str(e)}

    return {
        "success": True,
        "po_id": po_id,
        "status": "DISPATCHED",
        "shipment_id": shipment_id,
        "message": f"Approved {po_id} and dispatched {shipment_id}",
    }


def get_bulk_orders(status: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return bulk orders list for UI / governance inspection."""
    with get_connection() as conn:
        if status:
            rows = conn.execute("SELECT * FROM bulk_orders WHERE status = ? ORDER BY created_at DESC", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM bulk_orders ORDER BY created_at DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["allocations"] = json.loads(d["allocations_json"])
        except Exception:
            d["allocations"] = {}
        out.append(d)
    return out


def find_rebalance_options(sku: Optional[str] = None) -> List[Dict[str, Any]]:
    """Identify surplus donor branches that can rebalance stock to deficit branches."""
    forecast = predict_inventory_shortages(horizon_days=14)
    if sku:
        forecast = forecast[forecast["sku"] == sku]

    options: List[Dict[str, Any]] = []
    for s_key, grp in forecast.groupby("sku"):
        deficits = grp[grp["risk_level"].isin(["Critical", "Warning"])]
        donors = grp[(grp["risk_level"] == "Healthy") & (grp["stock_on_hand"] > grp["safety_stock"] * 1.2)]
        for _, d_row in deficits.iterrows():
            need = max(25, int(d_row["safety_stock"] - d_row["stock_on_hand"] + d_row["burn_rate"] * 3))
            for _, s_row in donors.iterrows():
                if s_row["branch"] == d_row["branch"]:
                    continue
                surplus = int(s_row["stock_on_hand"] - s_row["safety_stock"] * 1.1)
                if surplus < 20:
                    continue
                qty = min(need, surplus)
                c1 = LOCATION_COORDS.get(s_row["branch"], LOCATION_COORDS["Scranton"])
                c2 = LOCATION_COORDS.get(d_row["branch"], LOCATION_COORDS["Scranton"])
                dist_km = round(_haversine_km(c1[0], c1[1], c2[0], c2[1]), 1)
                weight_t = (qty * 20.0) / 1000.0
                co2e_kg = round(93.0 * weight_t * dist_km / 1000.0, 2)
                transfer_cost = round(75.0 + 0.18 * weight_t * dist_km, 2)
                options.append({
                    "from_branch": s_row["branch"],
                    "to_branch": d_row["branch"],
                    "sku": s_key,
                    "item_name": d_row["item_name"],
                    "transfer_qty": int(qty),
                    "donor_surplus_available": int(surplus),
                    "distance_km": dist_km,
                    "estimated_cost_usd": transfer_cost,
                    "co2e_kg": co2e_kg,
                    "days_cover_gained": round(qty / max(0.1, float(d_row["burn_rate"])), 1),
                })

    options.sort(key=lambda x: (x["distance_km"], -x["days_cover_gained"]))
    return options


def execute_interbranch_transfer(from_branch: str, to_branch: str, sku: str, qty: int) -> Dict[str, Any]:
    """Atomically transfer stock from donor branch to recipient branch with audit + outbox."""
    if qty <= 0:
        return {"success": False, "error": "Transfer quantity must be positive"}
    if from_branch == to_branch:
        return {"success": False, "error": "Source and destination branch must differ"}

    now = datetime.utcnow().isoformat() + "Z"
    now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    transfer_id = f"XFER-{from_branch[:3].upper()}-{to_branch[:3].upper()}-{datetime.utcnow().strftime('%H%M%S')}"

    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            src = conn.execute(
                "SELECT stock_on_hand FROM inventory WHERE branch = ? AND sku = ?",
                (from_branch, sku),
            ).fetchone()
            dst = conn.execute(
                "SELECT stock_on_hand FROM inventory WHERE branch = ? AND sku = ?",
                (to_branch, sku),
            ).fetchone()
            if not src or not dst:
                conn.rollback()
                return {"success": False, "error": "Invalid branch/SKU combination"}
            if src["stock_on_hand"] < qty:
                conn.rollback()
                return {"success": False, "error": f"Insufficient stock at {from_branch} ({src['stock_on_hand']} < {qty})"}

            new_src = src["stock_on_hand"] - qty
            new_dst = dst["stock_on_hand"] + qty

            conn.execute(
                "UPDATE inventory SET stock_on_hand = ?, last_updated = ? WHERE branch = ? AND sku = ?",
                (new_src, now_local, from_branch, sku),
            )
            conn.execute(
                "UPDATE inventory SET stock_on_hand = ?, last_updated = ? WHERE branch = ? AND sku = ?",
                (new_dst, now_local, to_branch, sku),
            )
            conn.execute("""
                INSERT INTO stock_adjustments (timestamp, branch, sku, delta, reason, reference_type, reference_id)
                VALUES (?, ?, ?, ?, ?, 'interbranch_transfer_out', ?)
            """, (now_local, from_branch, sku, -qty, f"Rebalance transfer to {to_branch}", transfer_id))
            conn.execute("""
                INSERT INTO stock_adjustments (timestamp, branch, sku, delta, reason, reference_type, reference_id)
                VALUES (?, ?, ?, ?, ?, 'interbranch_transfer_in', ?)
            """, (now_local, to_branch, sku, qty, f"Rebalance transfer from {from_branch}", transfer_id))

            diff = json.dumps({
                "event": "INTERBRANCH_TRANSFER",
                "transfer_id": transfer_id,
                "from_branch": from_branch,
                "to_branch": to_branch,
                "sku": sku,
                "qty": qty,
                "from_new_stock": new_src,
                "to_new_stock": new_dst,
            })
            append_audit_event("inventory", transfer_id, diff, "rebalance_engine", conn=conn)
            conn.execute("""
                INSERT OR IGNORE INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                VALUES (?, 'interbranch_transfer', ?, ?, ?)
            """, (f"xfer:{transfer_id}:{now}", transfer_id, diff, now))
            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": str(e)}

    return {
        "success": True,
        "transfer_id": transfer_id,
        "from_branch": from_branch,
        "to_branch": to_branch,
        "sku": sku,
        "qty": qty,
        "from_new_stock": new_src,
        "to_new_stock": new_dst,
    }


# Import datetime for adjust_stock
from datetime import datetime
import random

if __name__ == "__main__":
    print("Running inventory smoke tests...")

    # Test load functions
    inv = load_inventory()
    assert len(inv) == 18, f"Expected 18 inventory rows, got {len(inv)}"
    print(f"[PASS] load_inventory: {len(inv)} rows")

    usage = load_usage_history()
    assert len(usage) == 18 * 21, f"Expected 378 usage rows, got {len(usage)}"
    print(f"[PASS] load_usage_history: {len(usage)} rows")

    manifest = load_shipment_manifest()
    assert len(manifest) == 8, f"Expected 8 manifest rows, got {len(manifest)}"
    print(f"[PASS] load_shipment_manifest: {len(manifest)} rows")

    # Test predict_inventory_shortages
    forecast = predict_inventory_shortages(horizon_days=14)
    assert len(forecast) == 18
    assert "risk_level" in forecast.columns
    assert "shortage_reason" in forecast.columns
    assert "days_until_stockout" in forecast.columns

    # Check Scranton DM-A4-COPY is Critical with SHP-101 mentioned
    scranton_copy = forecast[(forecast["branch"] == "Scranton") & (forecast["sku"] == "DM-A4-COPY")]
    assert len(scranton_copy) == 1
    scranton_copy = scranton_copy.iloc[0]
    assert scranton_copy["risk_level"] == "Critical", f"Expected Critical, got {scranton_copy['risk_level']}"
    assert "SHP-101" in scranton_copy["shortage_reason"], f"SHP-101 not mentioned in: {scranton_copy['shortage_reason']}"
    print(f"[PASS] predict_inventory_shortages: Scranton DM-A4-COPY is Critical with SHP-101 reason")

    # Test get_inventory_kpis
    kpis = get_inventory_kpis(forecast)
    assert "total_skus" in kpis
    assert "critical_count" in kpis
    assert kpis["critical_count"] >= 1  # At least Scranton DM-A4-COPY
    print(f"[PASS] get_inventory_kpis: {kpis}")

    # Test get_stock_projection
    proj = get_stock_projection("Scranton", "DM-A4-COPY", horizon_days=7)
    assert len(proj) == 8  # 0-7 days
    assert "projected_stock" in proj.columns
    print(f"[PASS] get_stock_projection: {len(proj)} days")

    # Test get_restock_recommendations
    recs = get_restock_recommendations(forecast)
    assert len(recs) >= 1
    assert "estimated_cost" in recs.columns
    print(f"[PASS] get_restock_recommendations: {len(recs)} recommendations")

    # Test filter_inventory
    filtered = filter_inventory(forecast, risk_level="Critical")
    assert all(filtered["risk_level"] == "Critical")
    filtered = filter_inventory(forecast, branch="Scranton")
    assert all(filtered["branch"] == "Scranton")
    print(f"[PASS] filter_inventory works")

    # Test adjust_stock
    original_stock = inv[(inv["branch"] == "Scranton") & (inv["sku"] == "DM-CRD-STCK")]["stock_on_hand"].values[0]
    result = adjust_stock("Scranton", "DM-CRD-STCK", 50, "Test adjustment")
    assert result is True
    inv_after = load_inventory()
    new_stock = inv_after[(inv_after["branch"] == "Scranton") & (inv_after["sku"] == "DM-CRD-STCK")]["stock_on_hand"].values[0]
    assert new_stock == original_stock + 50
    # Restore
    adjust_stock("Scranton", "DM-CRD-STCK", -50, "Restore test")
    print(f"[PASS] adjust_stock works")

    # Test create_restock_shipment
    from backend.shipments import load_shipments
    shipments_before = load_shipments()
    count_before = len(shipments_before)

    new_shipment_id = create_restock_shipment("Scranton", "DM-A4-COPY", 200, "Prince Family Paper")
    assert new_shipment_id.startswith("SHP-")

    shipments_after = load_shipments()
    assert len(shipments_after) == count_before + 1
    new_shipment = shipments_after[shipments_after["id"] == new_shipment_id].iloc[0]
    assert new_shipment["to"] == "Scranton"
    assert new_shipment["status"] == "In Transit"

    # Verify manifest entry
    manifest_after = load_shipment_manifest()
    manifest_row = manifest_after[(manifest_after["shipment_id"] == new_shipment_id) &
                                   (manifest_after["branch"] == "Scranton") &
                                   (manifest_after["sku"] == "DM-A4-COPY")]
    assert len(manifest_row) == 1
    assert manifest_row.iloc[0]["quantity"] == 200
    assert manifest_row.iloc[0]["received_to_inventory"] == 0
    print(f"[PASS] create_restock_shipment: created {new_shipment_id}")

    # Test sync_delivered_shipments idempotency
    # Update the new shipment to Delivered
    from backend.shipments import update_shipment_status
    update_shipment_status(new_shipment_id, "Delivered", "Scranton Warehouse")

    # First sync
    processed1 = sync_delivered_shipments()
    assert processed1 == 1

    # Check stock increased
    inv_after_sync = load_inventory()
    stock_after_sync = inv_after_sync[(inv_after_sync["branch"] == "Scranton") &
                                       (inv_after_sync["sku"] == "DM-A4-COPY")]["stock_on_hand"].values[0]

    # Second sync (should be idempotent)
    processed2 = sync_delivered_shipments()
    assert processed2 == 0

    # Stock should not have increased again
    inv_after_sync2 = load_inventory()
    stock_after_sync2 = inv_after_sync2[(inv_after_sync2["branch"] == "Scranton") &
                                         (inv_after_sync2["sku"] == "DM-A4-COPY")]["stock_on_hand"].values[0]
    assert stock_after_sync2 == stock_after_sync
    print(f"[PASS] sync_delivered_shipments idempotent: processed {processed1} then {processed2}")

    # Test simulate_usage_day
    sim_result = simulate_usage_day()
    assert "date" in sim_result
    assert "skus_updated" in sim_result
    assert sim_result["skus_updated"] > 0
    print(f"[PASS] simulate_usage_day: {sim_result['skus_updated']} SKUs updated")

    # ===== NEW FUNCTION TESTS =====

    # Test compute_advanced_inventory_metrics
    adv = compute_advanced_inventory_metrics("DM-A4-COPY", "Scranton", lead_time_mean=7.0, lead_time_std=1.5, service_level=0.95)
    assert "inventory_position" in adv
    assert "safety_stock" in adv
    assert "reorder_point" in adv
    assert "demand_variance_pct" in adv
    assert "lead_time_variance_pct" in adv
    assert "wape" in adv
    assert "mae" in adv
    assert "is_intermittent" in adv
    assert "adi" in adv
    assert abs(adv["demand_variance_pct"] + adv["lead_time_variance_pct"] - 100.0) < 0.1
    print(f"[PASS] compute_advanced_inventory_metrics: IP={adv['inventory_position']}, SS={adv['safety_stock']}, ROP={adv['reorder_point']}, demand_var%={adv['demand_variance_pct']}, LT_var%={adv['lead_time_variance_pct']}")

    # Test get_sawtooth_series
    saw = get_sawtooth_series("DM-A4-COPY", "Scranton", horizon_days=14)
    assert "series" in saw
    assert "rop" in saw
    assert "safety_stock" in saw
    assert "lead_time_window" in saw
    assert len(saw["series"]) == 15  # 0-14 days
    print(f"[PASS] get_sawtooth_series: {len(saw['series'])} points, ROP={saw['rop']}, SS={saw['safety_stock']}")

    # Test flag_eta_anomalies
    eta_anomalies = flag_eta_anomalies(z_threshold=3.0)
    assert isinstance(eta_anomalies, pd.DataFrame)
    print(f"[PASS] flag_eta_anomalies: {len(eta_anomalies)} anomalies flagged")

    print("\n[SUCCESS] All inventory smoke tests passed!")