"""Shipment tracking backend for Dunder Mifflin Supply Chain."""

from pathlib import Path
import pandas as pd
from datetime import datetime


DATA_PATH = Path(__file__).parent.parent / "data" / "shipments.csv"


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
    return new_id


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
    original_status = original_df.loc[original_df["id"] == "SHP-101", "status"].values[0]
    original_location = original_df.loc[original_df["id"] == "SHP-101", "current_location"].values[0]

    result = update_shipment_status("SHP-101", "Found", "Scranton Warehouse")
    assert result is True

    df_updated = pd.read_csv(DATA_PATH)
    assert df_updated.loc[df_updated["id"] == "SHP-101", "status"].values[0] == "Found"
    assert df_updated.loc[df_updated["id"] == "SHP-101", "current_location"].values[0] == "Scranton Warehouse"
    print("[PASS] update_shipment_status works")

    # Restore original
    original_df.to_csv(DATA_PATH, index=False)

    # Test update_shipment_status with non-existent ID
    result = update_shipment_status("SHP-999", "Test")
    assert result is False
    print("[PASS] update_shipment_status handles missing ID")

    # Test add_shipment (add then remove to keep CSV clean)
    original_count = len(pd.read_csv(DATA_PATH))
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

    # Restore original CSV (remove test row)
    original_df.to_csv(DATA_PATH, index=False)

    print("\n[SUCCESS] All smoke tests passed!")