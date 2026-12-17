"""SQLite database layer for Dunder Mifflin Supply Chain."""

import sqlite3
import pandas as pd
from pathlib import Path
from contextlib import contextmanager
from datetime import date, timedelta
import random

DB_PATH = Path(__file__).parent.parent / "data" / "dunder_supply.db"
SHIPMENTS_CSV = Path(__file__).parent.parent / "data" / "shipments.csv"
EVENTS_CSV = Path(__file__).parent.parent / "data" / "shipment_events.csv"


@contextmanager
def get_connection():
    """Short-lived SQLite connection with foreign keys enabled."""
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Initialize database schema and seed data if empty."""
    with get_connection() as conn:
        # Create tables
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS shipments (
            id TEXT PRIMARY KEY,
            supplier TEXT NOT NULL,
            origin TEXT NOT NULL,
            destination TEXT NOT NULL,
            current_location TEXT NOT NULL,
            due_date TEXT NOT NULL,
            status TEXT NOT NULL,
            last_updated TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS shipment_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            shipment_id TEXT NOT NULL,
            status TEXT NOT NULL,
            location TEXT NOT NULL,
            note TEXT NOT NULL,
            FOREIGN KEY (shipment_id) REFERENCES shipments(id)
        );

        CREATE TABLE IF NOT EXISTS inventory (
            branch TEXT NOT NULL,
            sku TEXT NOT NULL,
            item_name TEXT NOT NULL,
            category TEXT NOT NULL,
            stock_on_hand INTEGER NOT NULL,
            safety_stock INTEGER NOT NULL,
            lead_time_days INTEGER NOT NULL,
            unit_cost REAL NOT NULL,
            case_size INTEGER NOT NULL,
            primary_supplier TEXT NOT NULL,
            avg_daily_usage REAL NOT NULL,
            last_updated TEXT NOT NULL,
            PRIMARY KEY (branch, sku)
        );

        CREATE TABLE IF NOT EXISTS inventory_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            branch TEXT NOT NULL,
            sku TEXT NOT NULL,
            units_used INTEGER NOT NULL,
            FOREIGN KEY (branch, sku) REFERENCES inventory(branch, sku)
        );

        CREATE TABLE IF NOT EXISTS shipment_manifest (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shipment_id TEXT NOT NULL,
            branch TEXT NOT NULL,
            sku TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            received_to_inventory INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (shipment_id) REFERENCES shipments(id),
            FOREIGN KEY (branch, sku) REFERENCES inventory(branch, sku)
        );

        CREATE TABLE IF NOT EXISTS stock_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            branch TEXT NOT NULL,
            sku TEXT NOT NULL,
            delta INTEGER NOT NULL,
            reason TEXT NOT NULL,
            reference_type TEXT,
            reference_id TEXT,
            FOREIGN KEY (branch, sku) REFERENCES inventory(branch, sku)
        );
        """)

        # Check if already seeded
        cursor = conn.execute("SELECT COUNT(*) FROM shipments")
        if cursor.fetchone()[0] > 0:
            return  # Already seeded

        # Seed shipments from CSV (rename columns to match SQL schema)
        shipments_df = pd.read_csv(SHIPMENTS_CSV)
        shipments_df = shipments_df.rename(columns={"from": "origin", "to": "destination"})
        shipments_df.to_sql("shipments", conn, if_exists="append", index=False)

        # Seed shipment_events from CSV
        events_df = pd.read_csv(EVENTS_CSV)
        events_df.to_sql("shipment_events", conn, if_exists="append", index=False)

        # Seed inventory with 14 SKUs across all destination branches
        # Branches from shipments.csv: Scranton, Nashua, Utica, Albany, Stamford
        inventory_data = [
            # Scranton (SHP-101 Missing, SHP-102 Delayed, SHP-108 Delayed)
            ("Scranton", "DM-A4-COPY", "A4 Copy Paper 8.5x11 20lb", "Copy Paper", 120, 200, 7, 5.50, 100, "Prince Family Paper", 28.5, "2026-12-17"),
            ("Scranton", "DM-LTR-PREM", "Letter Premium Paper 24lb", "Premium Paper", 180, 150, 5, 8.75, 50, "HammerMill Paper", 22.0, "2026-12-17"),
            ("Scranton", "DM-ENV-BIZ", "Business Envelopes #10", "Envelopes", 300, 100, 3, 0.12, 500, "W.B. Mason", 15.0, "2026-12-17"),
            ("Scranton", "DM-CRD-STCK", "Card Stock 65lb White", "Card Stock", 250, 80, 7, 12.00, 50, "Staples Distribution", 8.5, "2026-12-17"),
            ("Scranton", "DM-GLS-PHT", "Glossy Photo Paper 8.5x11", "Photo Paper", 95, 60, 5, 18.00, 25, "Staples Distribution", 6.0, "2026-12-17"),
            # Nashua (SHP-103 In Transit, SHP-106 Delivered)
            ("Nashua", "DM-A4-COPY", "A4 Copy Paper 8.5x11 20lb", "Copy Paper", 450, 200, 7, 5.50, 100, "Prince Family Paper", 25.0, "2026-12-17"),
            ("Nashua", "DM-LGL-PAD", "Legal Pads 8.5x14 Canary", "Legal Pads", 95, 80, 5, 3.25, 50, "Staples Distribution", 12.0, "2026-12-17"),
            ("Nashua", "DM-ENV-BIZ", "Business Envelopes #10", "Envelopes", 400, 100, 3, 0.12, 500, "W.B. Mason", 14.0, "2026-12-17"),
            ("Nashua", "DM-GLS-PHT", "Glossy Photo Paper 8.5x11", "Photo Paper", 120, 60, 5, 18.00, 25, "Staples Distribution", 5.5, "2026-12-17"),
            # Utica (SHP-104 In Transit)
            ("Utica", "DM-LTR-PREM", "Letter Premium Paper 24lb", "Premium Paper", 380, 150, 5, 8.75, 50, "HammerMill Paper", 18.0, "2026-12-17"),
            ("Utica", "DM-CRD-STCK", "Card Stock 65lb White", "Card Stock", 110, 80, 7, 12.00, 50, "Staples Distribution", 9.0, "2026-12-17"),
            ("Utica", "DM-A4-COPY", "A4 Copy Paper 8.5x11 20lb", "Copy Paper", 520, 200, 7, 5.50, 100, "Prince Family Paper", 22.0, "2026-12-17"),
            # Albany (SHP-107 In Transit, SHP-108 Delayed)
            ("Albany", "DM-LGL-PAD", "Legal Pads 8.5x14 Canary", "Legal Pads", 75, 80, 5, 3.25, 50, "Staples Distribution", 13.5, "2026-12-17"),
            ("Albany", "DM-ENV-BIZ", "Business Envelopes #10", "Envelopes", 350, 100, 3, 0.12, 500, "W.B. Mason", 13.0, "2026-12-17"),
            ("Albany", "DM-CRD-STCK", "Card Stock 65lb White", "Card Stock", 200, 80, 7, 12.00, 50, "Staples Distribution", 7.5, "2026-12-17"),
            # Stamford (SHP-103 In Transit, SHP-105 Delayed)
            ("Stamford", "DM-LGL-PAD", "Legal Pads 8.5x14 Canary", "Legal Pads", 85, 80, 5, 3.25, 50, "Staples Distribution", 13.0, "2026-12-17"),
            ("Stamford", "DM-A4-COPY", "A4 Copy Paper 8.5x11 20lb", "Copy Paper", 300, 200, 7, 5.50, 100, "Prince Family Paper", 20.0, "2026-12-17"),
            ("Stamford", "DM-ENV-BIZ", "Business Envelopes #10", "Envelopes", 280, 100, 3, 0.12, 500, "W.B. Mason", 11.0, "2026-12-17"),
        ]
        conn.executemany("""
            INSERT INTO inventory (branch, sku, item_name, category, stock_on_hand, safety_stock, lead_time_days, unit_cost, case_size, primary_supplier, avg_daily_usage, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, inventory_data)

        # Seed inventory_usage: 21 days ending 2026-12-17 for each (branch, sku)
        end_date = date(2026, 12, 17)
        start_date = end_date - timedelta(days=20)  # 21 days inclusive
        usage_data = []
        for branch, sku, _, _, _, _, _, _, _, _, avg_daily, _ in inventory_data:
            for d in range(21):
                usage_date = start_date + timedelta(days=d)
                # Add some realistic variation around the average
                variation = random.uniform(0.8, 1.2)
                units = max(1, int(round(avg_daily * variation)))
                usage_data.append((usage_date.isoformat(), branch, sku, units))
        conn.executemany("""
            INSERT INTO inventory_usage (date, branch, sku, units_used)
            VALUES (?, ?, ?, ?)
        """, usage_data)

        # Seed shipment_manifest
        manifest_data = [
            ("SHP-101", "Scranton", "DM-A4-COPY", 500, 0),  # Missing - not received
            ("SHP-102", "Scranton", "DM-LTR-PREM", 300, 0),  # Delayed - not received
            ("SHP-103", "Nashua", "DM-A4-COPY", 400, 0),     # In Transit - not received
            ("SHP-104", "Utica", "DM-LTR-PREM", 350, 0),     # In Transit - not received
            ("SHP-105", "Stamford", "DM-LGL-PAD", 250, 0),   # Delayed - not received
            ("SHP-106", "Nashua", "DM-ENV-BIZ", 500, 1),     # Delivered - received
            ("SHP-107", "Albany", "DM-ENV-BIZ", 450, 0),     # In Transit - not received
            ("SHP-108", "Scranton", "DM-CRD-STCK", 200, 0),  # Delayed - not received
        ]
        conn.executemany("""
            INSERT INTO shipment_manifest (shipment_id, branch, sku, quantity, received_to_inventory)
            VALUES (?, ?, ?, ?, ?)
        """, manifest_data)

        conn.commit()


def reset_database() -> None:
    """Drop all tables and re-initialize (for testing)."""
    with get_connection() as conn:
        conn.executescript("""
            DROP TABLE IF EXISTS stock_adjustments;
            DROP TABLE IF EXISTS shipment_manifest;
            DROP TABLE IF EXISTS inventory_usage;
            DROP TABLE IF EXISTS inventory;
            DROP TABLE IF EXISTS shipment_events;
            DROP TABLE IF EXISTS shipments;
        """)
        conn.commit()
    init_db()


def get_database_summary() -> dict:
    """Return summary of database table counts."""
    with get_connection() as conn:
        tables = [
            "shipments", "shipment_events", "inventory",
            "inventory_usage", "shipment_manifest", "stock_adjustments"
        ]
        summary = {}
        for table in tables:
            cursor = conn.execute(f"SELECT COUNT(*) FROM {table}")
            summary[table] = cursor.fetchone()[0]
        return summary


if __name__ == "__main__":
    print("Initializing database...")
    init_db()
    summary = get_database_summary()
    print("Database summary:")
    for table, count in summary.items():
        print(f"  {table}: {count} rows")
    print("Done!")