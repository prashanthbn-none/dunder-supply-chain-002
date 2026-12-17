"""Shipment tracking backend for Dunder Mifflin Supply Chain."""

from pathlib import Path
import pandas as pd
from datetime import datetime
import random


DATA_PATH = Path(__file__).parent.parent / "data" / "shipments.csv"
EVENTS_PATH = Path(__file__).parent.parent / "data" / "shipment_events.csv"


# Geographic coordinates for live map visualization
LOCATION_COORDS = {
    "Scranton": (41.4090, -75.6624),
    "Philadelphia": (39.9526, -75.1652),
    "Erie": (42.1292, -80.0851),
    "New York": (40.7128, -74.0060),
    "Utica": (43.1009, -75.2327),
    "Stamford": (41.0534, -73.5387),
    "Nashua": (42.7654, -71.4676),
    "Albany": (42.6526, -73.7562),
    "Syracuse": (43.0481, -76.1474),
    "Buffalo": (42.8864, -78.8784),
    "Allentown Hub": (40.6084, -75.4902),
    "Williamsport Depot": (41.2412, -77.0011),
    "Hartford Transit": (41.7658, -72.6734),
    "Binghamton Hub": (42.0987, -75.9180),
    "Rochester Hub": (43.1566, -77.6088),
    "Scranton Warehouse": (41.4090, -75.6624),
    "Philadelphia Warehouse": (39.9526, -75.1652),
    "Utica Dispatch": (43.1009, -75.2327),
    "Stamford Hub": (41.0534, -73.5387),
    "Albany Distribution Center": (42.6526, -73.7562),
    "Syracuse Transfer": (43.0481, -76.1474),
    "Nashua Warehouse": (42.7654, -71.4676),
}


def _log_event(shipment_id: str, status: str, location: str, note: str) -> None:
    """Append a new event row to the shipment events CSV."""
    event_row = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "shipment_id": shipment_id,
        "status": status,
        "location": location,
        "note": note,
    }
    # Read existing events, append new row, write back
    try:
        events_df = pd.read_csv(EVENTS_PATH)
    except FileNotFoundError:
        events_df = pd.DataFrame(columns=["timestamp", "shipment_id", "status", "location", "note"])
    events_df = pd.concat([events_df, pd.DataFrame([event_row])], ignore_index=True)
    events_df.to_csv(EVENTS_PATH, index=False)


def load_shipments() -> pd.DataFrame:
    """Read shipments CSV and add needs_attention column."""
    df = pd.read_csv(DATA_PATH)
    df["needs_attention"] = df["status"].isin(["Delayed", "Missing"])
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
    """Update shipment status, optional location, and timestamp. Write back to CSV."""
    df = pd.read_csv(DATA_PATH)
    mask = df["id"] == shipment_id
    if not mask.any():
        return False
    df.loc[mask, "status"] = new_status
    if new_location is not None:
        df.loc[mask, "current_location"] = new_location
    df.loc[mask, "last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    df.to_csv(DATA_PATH, index=False)

    # Log the event
    location_for_log = new_location if new_location is not None else df.loc[mask, "current_location"].values[0]
    _log_event(
        shipment_id=shipment_id,
        status=new_status,
        location=location_for_log,
        note=f"Status updated to {new_status} at {location_for_log}"
    )
    return True


def add_shipment(supplier: str, origin: str, destination: str, due_date: str) -> str:
    """Add a new shipment with auto-incremented ID. Returns the new ID."""
    df = pd.read_csv(DATA_PATH)
    # Extract numeric part from existing IDs (e.g., SHP-101 -> 101)
    existing_numbers = df["id"].str.extract(r"SHP-(\d+)")[0].astype(int)
    next_num = existing_numbers.max() + 1 if not existing_numbers.empty else 101
    new_id = f"SHP-{next_num}"

    new_row = {
        "id": new_id,
        "supplier": supplier,
        "from": origin,
        "to": destination,
        "current_location": f"{origin} Dispatch",
        "due_date": due_date,
        "status": "In Transit",
        "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)
    df.to_csv(DATA_PATH, index=False)

    # Log the event
    _log_event(
        shipment_id=new_id,
        status="In Transit",
        location=f"{origin} Dispatch",
        note=f"New shipment created from {origin} to {destination}"
    )
    return new_id


def get_shipment_history(shipment_id: str | None = None) -> pd.DataFrame:
    """Return the event log sorted newest-first, optionally filtered by shipment_id."""
    try:
        events_df = pd.read_csv(EVENTS_PATH)
    except FileNotFoundError:
        return pd.DataFrame(columns=["timestamp", "shipment_id", "status", "location", "note"])

    if shipment_id is not None:
        events_df = events_df[events_df["shipment_id"] == shipment_id]

    # Sort by timestamp descending (newest first)
    events_df = events_df.sort_values("timestamp", ascending=False).reset_index(drop=True)
    return events_df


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


if __name__ == "__main__":
    print("Running smoke tests...")

    # Test load_shipments
    df = load_shipments()
    assert len(df) == 8, f"Expected 8 rows, got {len(df)}"
    assert "needs_attention" in df.columns, "needs_attention column missing"
    assert df["needs_attention"].dtype == bool, "needs_attention should be boolean"
    print("[PASS] load_shipments works")

    # Test get_shipment_kpis
    kpis = get_shipment_kpis(df)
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
    original_df = pd.read_csv(DATA_PATH)
    original_events = pd.read_csv(EVENTS_PATH)
    original_status = original_df.loc[original_df["id"] == "SHP-101", "status"].values[0]
    original_location = original_df.loc[original_df["id"] == "SHP-101", "current_location"].values[0]

    result = update_shipment_status("SHP-101", "Found", "Scranton Warehouse")
    assert result is True

    df_updated = pd.read_csv(DATA_PATH)
    assert df_updated.loc[df_updated["id"] == "SHP-101", "status"].values[0] == "Found"
    assert df_updated.loc[df_updated["id"] == "SHP-101", "current_location"].values[0] == "Scranton Warehouse"
    print("[PASS] update_shipment_status works")

    # Verify event was logged
    events_after_update = pd.read_csv(EVENTS_PATH)
    assert len(events_after_update) == len(original_events) + 1
    new_event = events_after_update.iloc[-1]
    assert new_event["shipment_id"] == "SHP-101"
    assert new_event["status"] == "Found"
    print("[PASS] update_shipment_status logs event")

    # Restore original
    original_df.to_csv(DATA_PATH, index=False)
    original_events.to_csv(EVENTS_PATH, index=False)

    # Test update_shipment_status with non-existent ID
    result = update_shipment_status("SHP-999", "Test")
    assert result is False
    print("[PASS] update_shipment_status handles missing ID")

    # Test add_shipment (add then remove to keep CSV clean)
    original_count = len(pd.read_csv(DATA_PATH))
    original_events_count = len(pd.read_csv(EVENTS_PATH))
    new_id = add_shipment("Test Supplier", "Test Origin", "Test Destination", "2024-12-30")
    assert new_id == f"SHP-{original_count + 101}"  # SHP-109

    df_after_add = pd.read_csv(DATA_PATH)
    assert len(df_after_add) == original_count + 1
    new_row = df_after_add[df_after_add["id"] == new_id].iloc[0]
    assert new_row["supplier"] == "Test Supplier"
    assert new_row["from"] == "Test Origin"
    assert new_row["to"] == "Test Destination"
    assert new_row["current_location"] == "Test Origin Dispatch"
    assert new_row["status"] == "In Transit"
    print("[PASS] add_shipment works")

    # Verify event was logged for new shipment
    events_after_add = pd.read_csv(EVENTS_PATH)
    assert len(events_after_add) == original_events_count + 1
    new_event = events_after_add.iloc[-1]
    assert new_event["shipment_id"] == new_id
    assert new_event["status"] == "In Transit"
    print("[PASS] add_shipment logs event")

    # Restore original CSV (remove test row)
    original_df.to_csv(DATA_PATH, index=False)
    original_events.to_csv(EVENTS_PATH, index=False)

    # Test get_shipment_history
    history = get_shipment_history()
    assert len(history) >= 10  # At least the seeded events
    assert list(history.columns) == ["timestamp", "shipment_id", "status", "location", "note"]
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
    original_df2 = pd.read_csv(DATA_PATH)
    original_events2 = pd.read_csv(EVENTS_PATH)
    result = simulate_live_event()
    assert "shipment_id" in result
    assert "new_status" in result
    assert "new_location" in result
    assert "message" in result
    assert result["shipment_id"] is not None
    print("[PASS] simulate_live_event works")

    # Verify event was logged
    events_after_sim = pd.read_csv(EVENTS_PATH)
    assert len(events_after_sim) == len(original_events2) + 1
    print("[PASS] simulate_live_event logs event")

    # Restore original
    original_df2.to_csv(DATA_PATH, index=False)
    original_events2.to_csv(EVENTS_PATH, index=False)

    print("\n[SUCCESS] All smoke tests passed!")