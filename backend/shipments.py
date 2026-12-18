"""Shipment tracking backend for Dunder Mifflin Supply Chain."""

from pathlib import Path
import pandas as pd
from datetime import datetime
import random

from .db import get_connection, init_db, LOCATION_COORDS

# Ensure DB is initialized
init_db()


def _log_event(shipment_id: str, status: str, location: str, note: str) -> None:
    """Append a new event row to the shipment events table."""
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO shipment_events (timestamp, shipment_id, status, location, note)
            VALUES (?, ?, ?, ?, ?)
        """, (
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            shipment_id,
            status,
            location,
            note
        ))
        conn.commit()


def load_shipments() -> pd.DataFrame:
    """Read shipments from SQLite and add needs_attention column."""
    with get_connection() as conn:
        df = pd.read_sql("SELECT * FROM shipments", conn)
    df["needs_attention"] = df["status"].isin(["Delayed", "Missing"])
    # Alias origin/destination to from/to for backward compatibility
    df = df.rename(columns={"origin": "from", "destination": "to"})
    return df


def get_shipment_kpis(df: pd.DataFrame) -> dict:
    """Return KPI counts from shipments DataFrame."""
    total = len(df)
    missing = int((df["status"] == "Missing").sum())
    delayed = int((df["status"] == "Delayed").sum())
    on_track = int(((df["status"] == "In Transit") | (df["status"] == "Delivered")).sum())
    return {
        "total": total,
        "missing": missing,
        "delayed": delayed,
        "on_track": on_track,
    }


def filter_shipments(df: pd.DataFrame, status: str = "All", branch: str = "All") -> pd.DataFrame:
    """Filter shipments by status and/or destination branch."""
    result = df.copy()
    if status != "All":
        result = result[result["status"] == status]
    if branch != "All":
        result = result[result["to"] == branch]
    return result


def update_shipment_status(shipment_id: str, new_status: str, new_location: str | None = None) -> bool:
    """Update shipment status, optional location, and timestamp. Write back to SQLite."""
    with get_connection() as conn:
        cursor = conn.execute("SELECT * FROM shipments WHERE id = ?", (shipment_id,))
        row = cursor.fetchone()
        if not row:
            return False

        current_location = new_location if new_location is not None else row["current_location"]
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        conn.execute("""
            UPDATE shipments
            SET status = ?, current_location = ?, last_updated = ?
            WHERE id = ?
        """, (new_status, current_location, now_str, shipment_id))
        conn.commit()

    # Log the event
    _log_event(
        shipment_id=shipment_id,
        status=new_status,
        location=current_location,
        note=f"Status updated to {new_status} at {current_location}"
    )
    return True


def add_shipment(supplier: str, origin: str, destination: str, due_date: str) -> str:
    """Add a new shipment with auto-incremented ID. Returns the new ID."""
    with get_connection() as conn:
        cursor = conn.execute("SELECT id FROM shipments")
        existing_ids = [row[0] for row in cursor.fetchall()]

    # Extract numeric part from existing IDs (e.g., SHP-101 -> 101)
    existing_numbers = []
    for sid in existing_ids:
        if sid.startswith("SHP-"):
            try:
                existing_numbers.append(int(sid[4:]))
            except ValueError:
                pass

    next_num = max(existing_numbers) + 1 if existing_numbers else 101
    new_id = f"SHP-{next_num}"

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    current_location = f"{origin} Dispatch"

    with get_connection() as conn:
        conn.execute("""
            INSERT INTO shipments (id, supplier, origin, destination, current_location, due_date, status, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (new_id, supplier, origin, destination, current_location, due_date, "In Transit", now_str))
        conn.commit()

    # Log the event
    _log_event(
        shipment_id=new_id,
        status="In Transit",
        location=current_location,
        note=f"New shipment created from {origin} to {destination}"
    )
    return new_id


def get_shipment_history(shipment_id: str | None = None) -> pd.DataFrame:
    """Return the event log sorted newest-first, optionally filtered by shipment_id."""
    with get_connection() as conn:
        if shipment_id is not None:
            df = pd.read_sql(
                "SELECT * FROM shipment_events WHERE shipment_id = ? ORDER BY timestamp DESC",
                conn, params=(shipment_id,)
            )
        else:
            df = pd.read_sql(
                "SELECT * FROM shipment_events ORDER BY timestamp DESC",
                conn
            )
    return df


def get_shipment_map_data(df: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of df with lat and lon columns mapped from current_location (fallback to 'to' branch)."""
    result = df.copy()

    def get_coords(row):
        # Try current_location first, then fall back to 'to' branch
        location = row.get("current_location", "")
        if location in LOCATION_COORDS:
            return LOCATION_COORDS[location]
        # Try the 'to' branch
        branch = row.get("to", "")
        if branch in LOCATION_COORDS:
            return LOCATION_COORDS[branch]
        # Default to Scranton
        return LOCATION_COORDS["Scranton"]

    coords = result.apply(get_coords, axis=1, result_type="expand")
    result["lat"] = coords[0]
    result["lon"] = coords[1]
    return result


def simulate_live_event() -> dict:
    """Pick a random non-delivered shipment, update its status/location realistically, and return what happened."""
    df = load_shipments()
    # Filter out delivered shipments
    non_delivered = df[df["status"] != "Delivered"]
    if non_delivered.empty:
        return {
            "shipment_id": None,
            "new_status": None,
            "new_location": None,
            "message": "No active shipments to simulate"
        }

    # Pick a random shipment
    shipment = non_delivered.sample(n=1).iloc[0]
    shipment_id = shipment["id"]
    current_status = shipment["status"]
    current_location = shipment["current_location"]
    destination = shipment["to"]

    # Define realistic transitions
    if current_status == "In Transit":
        # Can become Delivered or Delayed
        if random.random() < 0.7:  # 70% chance of delivery
            new_status = "Delivered"
            new_location = f"{destination} Warehouse"
            message = f"Shipment {shipment_id} delivered to {destination}"
        else:
            new_status = "Delayed"
            # Pick a hub/transfer point along the way
            hub_options = ["Allentown Hub", "Williamsport Depot", "Syracuse Transfer", "Binghamton Hub", "Rochester Hub", "Hartford Transit"]
            new_location = random.choice(hub_options)
            message = f"Shipment {shipment_id} delayed at {new_location}"
    elif current_status == "Delayed":
        # Can become In Transit (resolved) or stay Delayed at new location
        if random.random() < 0.6:  # 60% chance of recovery
            new_status = "In Transit"
            new_location = f"{current_location} (resumed)"
            message = f"Shipment {shipment_id} resumed transit from {current_location}"
        else:
            new_status = "Delayed"
            hub_options = ["Allentown Hub", "Williamsport Depot", "Syracuse Transfer", "Binghamton Hub", "Rochester Hub", "Hartford Transit"]
            new_location = random.choice(hub_options)
            message = f"Shipment {shipment_id} still delayed, now at {new_location}"
    elif current_status == "Missing":
        # Can become Found (In Transit) or stay Missing
        if random.random() < 0.3:  # 30% chance of recovery
            new_status = "In Transit"
            new_location = current_location
            message = f"Shipment {shipment_id} located and resumed transit"
        else:
            new_status = "Missing"
            new_location = current_location
            message = f"Shipment {shipment_id} still missing at {current_location}"
    else:
        # Fallback
        new_status = current_status
        new_location = current_location
        message = f"No status change for {shipment_id}"

    # Apply the update
    update_shipment_status(shipment_id, new_status, new_location)

    return {
        "shipment_id": shipment_id,
        "new_status": new_status,
        "new_location": new_location,
        "message": message
    }


def flag_eta_anomalies(shipment_ids: list = None, z_threshold: float = 3.0) -> pd.DataFrame:
    """
    Rolling Z-score (|z| > 3) ETA/delay anomaly flagging on shipments.
    Returns DataFrame with flagged shipments.

    Args:
        shipment_ids: Optional list of shipment IDs to check. If None, checks all active.
        z_threshold: Z-score threshold for anomaly detection (default 3.0).

    Returns:
        DataFrame with columns: shipment_id, origin, destination, current_status,
        current_delay_days, z_score, anomaly_type, flagged_at
    """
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
            # Use expanding window for rolling stats (excluding latest point)
            delays_series = pd.Series(delays)
            rolling_mean = delays_series.expanding().mean()
            rolling_std = delays_series.expanding().std()

            # Z-score for latest point (using stats up to previous point)
            latest_delay = delays[-1]
            if len(rolling_mean) > 1:
                mean_excl_latest = rolling_mean.iloc[-2]
                std_excl_latest = rolling_std.iloc[-2]
            else:
                mean_excl_latest = delays[:-1].mean()
                std_excl_latest = delays[:-1].std() if len(delays) > 2 else 0.0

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


if __name__ == "__main__":
    print("Running smoke tests...")

    # Reset database to clean state for testing
    from .db import reset_database
    reset_database()

    # Test load_shipments
    df = load_shipments()
    assert len(df) == 8, f"Expected 8 rows, got {len(df)}"
    assert "needs_attention" in df.columns, "needs_attention column missing"
    assert df["needs_attention"].dtype == bool, "needs_attention should be boolean"
    assert "from" in df.columns, "'from' column missing"
    assert "to" in df.columns, "'to' column missing"
    print("[PASS] load_shipments works")

    # Test get_shipment_kpis (check original 8 shipments)
    original_shipments = df[df["id"].str.match(r"SHP-10[1-8]")]
    kpis = get_shipment_kpis(original_shipments)
    assert kpis["total"] == 8
    assert kpis["missing"] == 1  # SHP-101
    assert kpis["delayed"] == 3  # SHP-102, SHP-105, SHP-108
    assert kpis["on_track"] == 4  # SHP-103, SHP-104, SHP-106, SHP-107
    print("[PASS] get_shipment_kpis works")

    # Test filter_shipments
    filtered = filter_shipments(df, status="Missing")
    assert len(filtered) == 1
    assert filtered.iloc[0]["id"] == "SHP-101"

    filtered = filter_shipments(df, branch="Scranton")
    assert len(filtered) == 3  # SHP-101, SHP-102, SHP-108

    filtered = filter_shipments(df, status="Delayed", branch="Scranton")
    assert len(filtered) == 2  # SHP-102, SHP-108
    print("[PASS] filter_shipments works")

    # Test update_shipment_status (read original, modify, verify, restore)
    with get_connection() as conn:
        original_df = pd.read_sql("SELECT * FROM shipments", conn)
        original_events = pd.read_sql("SELECT * FROM shipment_events", conn)
    original_status = original_df.loc[original_df["id"] == "SHP-101", "status"].values[0]
    original_location = original_df.loc[original_df["id"] == "SHP-101", "current_location"].values[0]

    # Valid transition: Missing -> In Transit
    result = update_shipment_status("SHP-101", "In Transit", "Scranton Warehouse")
    assert result is True

    df_updated = load_shipments()
    assert df_updated.loc[df_updated["id"] == "SHP-101", "status"].values[0] == "In Transit"
    assert df_updated.loc[df_updated["id"] == "SHP-101", "current_location"].values[0] == "Scranton Warehouse"
    print("[PASS] update_shipment_status works")

    # Verify event was logged
    with get_connection() as conn:
        events_after_update = pd.read_sql("SELECT * FROM shipment_events", conn)
    assert len(events_after_update) == len(original_events) + 1
    new_event = events_after_update.iloc[-1]
    assert new_event["shipment_id"] == "SHP-101"
    assert new_event["status"] == "In Transit"
    print("[PASS] update_shipment_status logs event")

    # Restore original
    with get_connection() as conn:
        conn.executescript("""
            DELETE FROM package_scans;
            DELETE FROM truck_packages;
            DELETE FROM truck_telemetry;
            DELETE FROM shipment_manifest;
            DELETE FROM shipment_events;
            DELETE FROM shipments;
        """)
        original_df.to_sql("shipments", conn, if_exists="append", index=False)
        original_events.to_sql("shipment_events", conn, if_exists="append", index=False)
        conn.commit()

    # Test update_shipment_status with non-existent ID
    result = update_shipment_status("SHP-999", "Test")
    assert result is False
    print("[PASS] update_shipment_status handles missing ID")

    # Test add_shipment (add then remove to keep DB clean)
    with get_connection() as conn:
        original_count = len(pd.read_sql("SELECT * FROM shipments", conn))
        original_events_count = len(pd.read_sql("SELECT * FROM shipment_events", conn))
    new_id = add_shipment("Test Supplier", "Test Origin", "Test Destination", "2024-12-30")
    assert new_id == f"SHP-{original_count + 101}"  # SHP-109

    df_after_add = load_shipments()
    assert len(df_after_add) == original_count + 1
    new_row = df_after_add[df_after_add["id"] == new_id].iloc[0]
    assert new_row["supplier"] == "Test Supplier"
    assert new_row["from"] == "Test Origin"
    assert new_row["to"] == "Test Destination"
    assert new_row["current_location"] == "Test Origin Dispatch"
    assert new_row["status"] == "In Transit"
    print("[PASS] add_shipment works")

    # Verify event was logged for new shipment
    with get_connection() as conn:
        events_after_add = pd.read_sql("SELECT * FROM shipment_events", conn)
    assert len(events_after_add) == original_events_count + 1
    new_event = events_after_add.iloc[-1]
    assert new_event["shipment_id"] == new_id
    assert new_event["status"] == "In Transit"
    print("[PASS] add_shipment logs event")

    # Restore original DB (remove test row)
    with get_connection() as conn:
        conn.executescript("DELETE FROM shipment_events; DELETE FROM shipment_manifest; DELETE FROM shipments;")
        original_df.to_sql("shipments", conn, if_exists="append", index=False)
        original_events.to_sql("shipment_events", conn, if_exists="append", index=False)
        conn.commit()

    # Test get_shipment_history
    history = get_shipment_history()
    assert len(history) >= 10  # At least the seeded events
    # Check expected columns exist (id is auto-increment PK)
    expected_cols = ["timestamp", "shipment_id", "status", "location", "note"]
    for col in expected_cols:
        assert col in history.columns, f"Missing column: {col}"
    # Should be sorted newest-first
    assert history["timestamp"].iloc[0] >= history["timestamp"].iloc[1]
    print("[PASS] get_shipment_history works (all)")

    history_shp101 = get_shipment_history("SHP-101")
    assert len(history_shp101) >= 2  # At least the two seeded events for SHP-101
    assert all(history_shp101["shipment_id"] == "SHP-101")
    print("[PASS] get_shipment_history works (filtered)")

    # Test get_shipment_map_data
    map_df = get_shipment_map_data(df)
    assert "lat" in map_df.columns
    assert "lon" in map_df.columns
    assert len(map_df) == len(df)
    # Check that coordinates are valid (not all NaN)
    assert map_df["lat"].notna().all()
    assert map_df["lon"].notna().all()
    # Check specific known locations
    shp101_row = map_df[map_df["id"] == "SHP-101"].iloc[0]
    assert shp101_row["lat"] == LOCATION_COORDS["Philadelphia Warehouse"][0]
    assert shp101_row["lon"] == LOCATION_COORDS["Philadelphia Warehouse"][1]
    print("[PASS] get_shipment_map_data works")

    # Test simulate_live_event
    with get_connection() as conn:
        original_df2 = pd.read_sql("SELECT * FROM shipments", conn)
        original_events2 = pd.read_sql("SELECT * FROM shipment_events", conn)
    result = simulate_live_event()
    assert "shipment_id" in result
    assert "new_status" in result
    assert "new_location" in result
    assert "message" in result
    assert result["shipment_id"] is not None
    print("[PASS] simulate_live_event works")

    # Verify event was logged
    with get_connection() as conn:
        events_after_sim = pd.read_sql("SELECT * FROM shipment_events", conn)
    assert len(events_after_sim) == len(original_events2) + 1
    print("[PASS] simulate_live_event logs event")

    # Restore original
    with get_connection() as conn:
        conn.executescript("DELETE FROM shipment_events; DELETE FROM shipment_manifest; DELETE FROM shipments;")
        original_df2.to_sql("shipments", conn, if_exists="append", index=False)
        original_events2.to_sql("shipment_events", conn, if_exists="append", index=False)
        conn.commit()

    print("\n[SUCCESS] All smoke tests passed!")