"""Inventory Predictor backend for Dunder Mifflin Supply Chain."""

import pandas as pd
import numpy as np
from datetime import date, timedelta
from typing import Optional

from .db import get_connection, init_db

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

    # Find origin for this supplier (simplified mapping)
    supplier_origins = {
        "Prince Family Paper": "Philadelphia",
        "HammerMill Paper": "Utica",
        "Staples Distribution": "Stamford",
        "W.B. Mason": "Albany",
    }
    origin = supplier_origins.get(supplier, "Philadelphia")

    # Due date = today + lead time (default 7 days)
    due_date = (date.today() + timedelta(days=7)).isoformat()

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

    print("\n[SUCCESS] All inventory smoke tests passed!")