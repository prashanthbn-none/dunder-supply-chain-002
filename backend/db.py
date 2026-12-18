"""SQLite database layer for Dunder Mifflin Supply Chain."""

import sqlite3
import pandas as pd
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime, date, timedelta
import random
import json
import hashlib

DB_PATH = Path(__file__).parent.parent / "data" / "dunder_supply.db"
SHIPMENTS_CSV = Path(__file__).parent.parent / "data" / "shipments.csv"
EVENTS_CSV = Path(__file__).parent.parent / "data" / "shipment_events.csv"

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
    "Rochester Hub": (43.1566, -77.6088),
    "Nashua Warehouse": (42.7654, -71.4676),
}


@contextmanager
def get_connection():
    """Short-lived SQLite connection with WAL mode, busy timeout, and foreign keys enabled.

    Uses isolation_level=None so manual BEGIN IMMEDIATE never conflicts with Python's
    implicit transactions. Closes cleanly via context manager to avoid Windows file locks.
    """
    conn = sqlite3.connect(DB_PATH, timeout=30.0, isolation_level=None)
    # Hardened SQLite settings
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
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

        CREATE TABLE IF NOT EXISTS sku_bulk_rules (
            sku TEXT PRIMARY KEY,
            pallet_size INTEGER NOT NULL,
            moq_units INTEGER NOT NULL,
            order_cost_usd REAL NOT NULL,
            holding_cost_rate REAL NOT NULL,
            tier1_min INTEGER NOT NULL,
            tier1_price REAL NOT NULL,
            tier2_min INTEGER NOT NULL,
            tier2_price REAL NOT NULL,
            tier3_min INTEGER NOT NULL,
            tier3_price REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS replenishment_policy (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            auto_replenish_enabled INTEGER DEFAULT 1,
            auto_approve_limit_usd REAL DEFAULT 5000.0,
            prefer_interbranch_rebalance INTEGER DEFAULT 1,
            consolidate_bulk_orders INTEGER DEFAULT 1,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS bulk_orders (
            po_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE,
            sku TEXT NOT NULL,
            total_units INTEGER NOT NULL,
            pallets INTEGER NOT NULL,
            unit_price_usd REAL NOT NULL,
            total_cost_usd REAL NOT NULL,
            transport_mode TEXT NOT NULL,
            allocations_json TEXT NOT NULL,
            triggered_by TEXT NOT NULL,
            status TEXT NOT NULL,
            shipment_id TEXT,
            created_at TEXT NOT NULL
        );

        -- Valid status transitions table
        CREATE TABLE IF NOT EXISTS valid_transitions (
            from_state TEXT NOT NULL,
            to_state TEXT NOT NULL,
            PRIMARY KEY (from_state, to_state)
        );

        -- Audit log for all entity changes with SHA-256 hash chain
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            diff_json TEXT NOT NULL,
            actor TEXT NOT NULL,
            created_at TEXT NOT NULL,
            prev_hash TEXT NOT NULL,
            entry_hash TEXT NOT NULL
        );

        -- Sync outbox for cloud synchronization
        CREATE TABLE IF NOT EXISTS sync_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idempotency_key TEXT NOT NULL UNIQUE,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            synced_to_cloud INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        -- ============================================================
        -- CHECKPOINT 3: Supplier Scorecard Tables
        -- ============================================================

        -- Suppliers master table
        CREATE TABLE IF NOT EXISTS suppliers (
            supplier_id TEXT PRIMARY KEY,
            supplier_name TEXT NOT NULL UNIQUE,
            base_unit_price REAL NOT NULL,
            esg_emission_factor REAL NOT NULL,  -- CO2e g/tonne-km
            contact_email TEXT,
            contact_phone TEXT,
            address TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- Supplier delivery history for performance scoring
        CREATE TABLE IF NOT EXISTS supplier_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            supplier_id TEXT NOT NULL,
            shipment_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            branch TEXT NOT NULL,
            planned_delivery_date TEXT NOT NULL,
            actual_delivery_date TEXT,
            quantity_ordered INTEGER NOT NULL,
            quantity_delivered INTEGER NOT NULL,
            quantity_missing INTEGER NOT NULL DEFAULT 0,
            quantity_tampered INTEGER NOT NULL DEFAULT 0,
            seal_status TEXT NOT NULL DEFAULT 'INTACT',  -- INTACT, BREACHED
            lead_time_days REAL,
            unit_cost REAL NOT NULL,
            status TEXT NOT NULL,  -- DELIVERED, IN_TRANSIT, DELAYED, MISSING, BREACHED
            created_at TEXT NOT NULL,
            FOREIGN KEY (supplier_id) REFERENCES suppliers(supplier_id)
        );

        -- Network ingest logs for external data feeds
        CREATE TABLE IF NOT EXISTS network_ingest_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL,  -- SUCCESS, FAILED, PARTIAL
            error_message TEXT,
            records_processed INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        );

        -- Agent tasks queue
        CREATE TABLE IF NOT EXISTS agent_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            priority INTEGER DEFAULT 5,
            status TEXT NOT NULL DEFAULT 'PENDING',  -- PENDING, RUNNING, COMPLETED, FAILED
            result_json TEXT,
            error_message TEXT,
            attempts INTEGER DEFAULT 0,
            max_attempts INTEGER DEFAULT 3,
            scheduled_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            created_at TEXT NOT NULL
        );

        -- Recommended actions from scoring engine
        CREATE TABLE IF NOT EXISTS recommended_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action_type TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            priority TEXT NOT NULL,  -- CRITICAL, HIGH, MEDIUM, LOW
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',  -- OPEN, IN_PROGRESS, RESOLVED, DISMISSED
            assigned_to TEXT,
            created_at TEXT NOT NULL,
            resolved_at TEXT
        );

        -- Truck GPS telemetry
        CREATE TABLE IF NOT EXISTS truck_telemetry (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shipment_id TEXT NOT NULL,
            truck_id TEXT NOT NULL,
            driver_name TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            speed_kmh REAL NOT NULL,
            heading_deg REAL NOT NULL,
            door_seal_status TEXT NOT NULL DEFAULT 'INTACT',
            gps_signal_ok INTEGER NOT NULL DEFAULT 1,
            inside_geofence INTEGER NOT NULL DEFAULT 0,
            cross_track_km REAL NOT NULL DEFAULT 0.0,
            dwell_minutes INTEGER NOT NULL DEFAULT 0,
            recorded_at TEXT NOT NULL,
            FOREIGN KEY (shipment_id) REFERENCES shipments(id)
        );

        -- Individual packages inside trucks
        CREATE TABLE IF NOT EXISTS truck_packages (
            package_id TEXT PRIMARY KEY,
            shipment_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            units_per_box INTEGER NOT NULL,
            weight_kg REAL NOT NULL,
            unit_value_usd REAL NOT NULL,
            rfid_tag TEXT NOT NULL,
            expected_status TEXT NOT NULL DEFAULT 'LOADED',
            current_status TEXT NOT NULL DEFAULT 'LOADED',
            last_checkpoint TEXT NOT NULL DEFAULT 'ORIGIN',
            updated_at TEXT NOT NULL,
            pallet_lat REAL,
            pallet_lon REAL,
            FOREIGN KEY (shipment_id) REFERENCES shipments(id)
        );

        -- Package scan events at checkpoints
        CREATE TABLE IF NOT EXISTS package_scans (
            scan_id INTEGER PRIMARY KEY AUTOINCREMENT,
            package_id TEXT NOT NULL,
            shipment_id TEXT NOT NULL,
            checkpoint_name TEXT NOT NULL,
            scan_type TEXT NOT NULL,
            lat REAL,
            lon REAL,
            inside_geofence INTEGER DEFAULT 0,
            seal_intact INTEGER DEFAULT 1,
            scanned_at TEXT NOT NULL,
            FOREIGN KEY (package_id) REFERENCES truck_packages(package_id),
            FOREIGN KEY (shipment_id) REFERENCES shipments(id)
        );

        -- Trigger: validate status transitions on shipments
        CREATE TRIGGER IF NOT EXISTS validate_shipment_status_transition
        BEFORE UPDATE OF status ON shipments
        WHEN NEW.status != OLD.status
        BEGIN
            SELECT CASE
                WHEN NOT EXISTS (
                    SELECT 1 FROM valid_transitions
                    WHERE from_state = OLD.status AND to_state = NEW.status
                ) THEN RAISE(ABORT, 'Invalid status transition from ' || OLD.status || ' to ' || NEW.status)
            END;
        END;
        """)

        # Seed valid_transitions
        transitions = [
            ('In Transit', 'Delivered'),
            ('In Transit', 'Delayed'),
            ('In Transit', 'Missing'),
            ('Delayed', 'In Transit'),
            ('Delayed', 'Delivered'),
            ('Delayed', 'Missing'),
            ('Missing', 'In Transit'),
            ('Missing', 'Delivered'),
            ('Pending', 'In Transit'),
            ('Pending', 'Delayed'),
            ('Dispatched', 'In Transit'),
            ('Dispatched', 'Delayed'),
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO valid_transitions (from_state, to_state) VALUES (?, ?)",
            transitions
        )

        # Check if already seeded
        cursor = conn.execute("SELECT COUNT(*) FROM shipments")
        if cursor.fetchone()[0] > 0:
            # Seed new tables if empty
            conn.execute("INSERT OR IGNORE INTO replenishment_policy (id, auto_replenish_enabled, auto_approve_limit_usd, prefer_interbranch_rebalance, consolidate_bulk_orders) VALUES (1, 1, 5000.0, 1, 1)")
            conn.execute("INSERT OR IGNORE INTO sku_bulk_rules (sku, pallet_size, moq_units, order_cost_usd, holding_cost_rate, tier1_min, tier1_price, tier2_min, tier2_price, tier3_min, tier3_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         ('DM-A4-COPY', 50, 250, 120.0, 0.20, 1, 5.50, 250, 5.10, 500, 4.60))
            return  # Already seeded

        # Seed shipments from CSV (rename columns to match SQL schema)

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

        # Seed additional tables
        _seed_additional_tables_if_empty(conn)

        # Seed supplier scorecard tables (Checkpoints 3)
        _seed_supplier_tables_if_empty(conn)

        conn.commit()


def _seed_additional_tables_if_empty(conn):
    """Seed truck_telemetry, truck_packages, package_scans if empty."""
    cursor = conn.execute("SELECT COUNT(*) FROM truck_telemetry")
    if cursor.fetchone()[0] > 0:
        return  # Already seeded

    from datetime import datetime

    # Location coordinates for route planning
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
        "Rochester Hub": (43.1566, -77.6088),
        "Nashua Warehouse": (42.7654, -71.4676),
    }

    # Get active shipments (In Transit)
    active_shipments = conn.execute("""
        SELECT id, origin, destination, current_location, status
        FROM shipments
        WHERE status IN ('In Transit', 'Delayed', 'Missing')
    """).fetchall()

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Seed truck_telemetry for active shipments
    telemetry_data = []
    for i, shipment in enumerate(active_shipments):
        shipment_id = shipment["id"]
        origin = shipment["origin"]
        destination = shipment["destination"]
        current_loc = shipment["current_location"]

        # Get origin and destination coordinates
        origin_lat, origin_lon = LOCATION_COORDS.get(origin, LOCATION_COORDS["Scranton"])
        dest_lat, dest_lon = LOCATION_COORDS.get(destination, LOCATION_COORDS["Scranton"])

        # Current position: if In Transit, somewhere along route; if Delayed, at current_location
        if shipment["status"] == "In Transit":
            # Place truck ~30-70% along route
            progress = 0.3 + (i * 0.1) % 0.4
            lat = origin_lat + (dest_lat - origin_lat) * progress
            lon = origin_lon + (dest_lon - origin_lon) * progress
            speed = 65.0 + random.uniform(-10, 10)
            heading = _calculate_heading(origin_lat, origin_lon, dest_lat, dest_lon)
            cross_track = random.uniform(0, 2.0)  # Small deviation
        else:  # Delayed
            loc_lat, loc_lon = LOCATION_COORDS.get(current_loc, (origin_lat, origin_lon))
            lat, lon = loc_lat, loc_lon
            speed = 0.0
            heading = 0.0
            cross_track = 0.0

        # Special case: SHP-101 has off-route incident
        if shipment_id == "SHP-101":
            # Place it off-route near Harrisburg (detour)
            lat, lon = 40.2732, -76.8867  # Harrisburg area
            cross_track = 132.0  # ~132 km cross-track deviation
            speed = 45.0
            heading = 315.0

        telemetry_data.append((
            shipment_id,
            f"TRK-{shipment_id[-3:]}",  # TRK-101, TRK-102, etc.
            f"Driver {chr(65 + i)}",    # Driver A, B, C...
            lat, lon, speed, heading,
            'INTACT' if shipment_id != "SHP-101" else 'BREACHED',  # SHP-101 has breached seal
            1,  # gps_signal_ok
            0,  # inside_geofence
            cross_track,
            0,  # dwell_minutes
            now
        ))

    conn.executemany("""
        INSERT INTO truck_telemetry (shipment_id, truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
                                     door_seal_status, gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, telemetry_data)

    # Seed truck_packages for all shipments (including delivered for completeness)
    all_shipments = conn.execute("SELECT id, origin, destination, current_location, status FROM shipments").fetchall()

    package_data = []
    scan_data = []

    for shipment in all_shipments:
        shipment_id = shipment["id"]
        origin = shipment["origin"]
        dest = shipment["destination"]

        # Get manifest for this shipment
        manifest_rows = conn.execute("""
            SELECT sku, quantity FROM shipment_manifest WHERE shipment_id = ?
        """, (shipment_id,)).fetchall()

        for manifest_row in manifest_rows:
            sku = manifest_row["sku"]
            total_qty = manifest_row["quantity"]

            # Break into packages (50 units per box, so 10 boxes for 500 units, etc.)
            units_per_box = 50
            num_packages = max(1, total_qty // units_per_box)
            if total_qty % units_per_box > 0:
                num_packages += 1

            # Get unit cost from inventory
            inv_row = conn.execute("""
                SELECT unit_cost FROM inventory WHERE branch = ? AND sku = ?
            """, (dest, sku)).fetchone()
            unit_cost = inv_row["unit_cost"] if inv_row else 10.0

            for pkg_idx in range(num_packages):
                pkg_id = f"PKG-{shipment_id[-3:]}-{pkg_idx + 1:02d}"
                actual_units = units_per_box if pkg_idx < num_packages - 1 or total_qty % units_per_box == 0 else total_qty % units_per_box

                # SHP-101: last 3 packages missing (theft simulation)
                if shipment_id == "SHP-101" and pkg_idx >= num_packages - 3:
                    current_status = "MISSING"
                    expected_status = "LOADED"
                    last_checkpoint = "Allentown Hub"
                elif shipment["status"] == "Delivered":
                    current_status = "DELIVERED"
                    expected_status = "DELIVERED"
                    last_checkpoint = f"{dest} Warehouse"
                elif shipment["status"] == "In Transit":
                    current_status = "IN_TRANSIT"
                    expected_status = "IN_TRANSIT"
                    last_checkpoint = origin + " Dispatch"
                else:  # Delayed
                    current_status = "IN_TRANSIT"
                    expected_status = "IN_TRANSIT"
                    last_checkpoint = shipment["current_location"]

                # Default pallet coords match truck coords
                origin_lat, origin_lon = LOCATION_COORDS.get(origin, LOCATION_COORDS["Scranton"])
                dest_lat, dest_lon = LOCATION_COORDS.get(dest, LOCATION_COORDS["Scranton"])
                if shipment["status"] == "In Transit":
                    progress = 0.3 + (hash(pkg_id) % 40) / 100.0
                    pallet_lat = origin_lat + (dest_lat - origin_lat) * progress
                    pallet_lon = origin_lon + (dest_lon - origin_lon) * progress
                elif shipment["status"] == "Delivered":
                    pallet_lat, pallet_lon = LOCATION_COORDS.get(dest + " Warehouse", LOCATION_COORDS[dest])
                else:
                    pallet_lat, pallet_lon = LOCATION_COORDS.get(shipment["current_location"], LOCATION_COORDS[origin])

                package_data.append((
                    pkg_id, shipment_id, sku, actual_units,
                    actual_units * 0.5,  # weight_kg (0.5 kg per unit)
                    unit_cost,  # unit_value_usd
                    f"RFID-{pkg_id}",  # rfid_tag
                    expected_status, current_status, last_checkpoint, now,
                    pallet_lat, pallet_lon
                ))

                # Add scan at origin
                origin_lat, origin_lon = LOCATION_COORDS.get(origin + " Dispatch", LOCATION_COORDS[origin])
                scan_data.append((
                    pkg_id, shipment_id, origin + " Dispatch", "LOAD",
                    origin_lat, origin_lon, 0, 1, now
                ))

                # Add scan at current checkpoint for In Transit
                if shipment["status"] in ("In Transit", "Delayed", "Missing"):
                    curr_lat, curr_lon = LOCATION_COORDS.get(shipment["current_location"], LOCATION_COORDS[origin])
                    seal_intact = 1 if shipment_id != "SHP-101" else 0
                    scan_data.append((
                        pkg_id, shipment_id, shipment["current_location"], "CHECKPOINT",
                        curr_lat, curr_lon, 0, seal_intact, now
                    ))

                # Add delivery scan for Delivered
                if shipment["status"] == "Delivered":
                    dest_lat, dest_lon = LOCATION_COORDS.get(dest + " Warehouse", LOCATION_COORDS[dest])
                    scan_data.append((
                        pkg_id, shipment_id, dest + " Warehouse", "UNLOAD",
                        dest_lat, dest_lon, 1, 1, now
                    ))

    conn.executemany("""
        INSERT INTO truck_packages (package_id, shipment_id, sku, units_per_box, weight_kg,
                                    unit_value_usd, rfid_tag, expected_status, current_status,
                                    last_checkpoint, updated_at, pallet_lat, pallet_lon)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, package_data)

    conn.executemany("""
        INSERT INTO package_scans (package_id, shipment_id, checkpoint_name, scan_type,
                                   lat, lon, inside_geofence, seal_intact, scanned_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, scan_data)

    conn.commit()


def _calculate_heading(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate initial bearing from point 1 to point 2 in degrees."""
    import math
    lat1_r = math.radians(lat1)
    lat2_r = math.radians(lat2)
    dlon = math.radians(lon2 - lon1)

    y = math.sin(dlon) * math.cos(lat2_r)
    x = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon)
    bearing = math.degrees(math.atan2(y, x))
    return (bearing + 360) % 360


def _seed_supplier_tables_if_empty(conn):
    """Seed suppliers, supplier_deliveries, network_ingest_logs, agent_tasks, recommended_actions if empty."""
    cursor = conn.execute("SELECT COUNT(*) FROM suppliers")
    if cursor.fetchone()[0] > 0:
        return  # Already seeded

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Seed 4 suppliers (Prince Family Paper = SHP-101, the problematic one)
    supplier_data = [
        ("SUP-001", "Prince Family Paper", 5.50, 0.25, "sales@princepaper.com", "+1-570-555-0101", "123 Paper Mill Rd, Scranton, PA", now, now),
        ("SUP-002", "HammerMill Paper", 8.75, 0.30, "orders@hammermill.com", "+1-215-555-0202", "456 Industrial Blvd, Philadelphia, PA", now, now),
        ("SUP-003", "W.B. Mason", 0.12, 0.15, "supply@wbmason.com", "+1-800-555-0303", "789 Commerce St, Stamford, CT", now, now),
        ("SUP-004", "Staples Distribution", 12.00, 0.35, "wholesale@staplesdist.com", "+1-888-555-0404", "321 Office Park Dr, Nashua, NH", now, now),
    ]
    conn.executemany("""
        INSERT INTO suppliers (supplier_id, supplier_name, base_unit_price, esg_emission_factor, contact_email, contact_phone, address, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, supplier_data)

    # Seed supplier_deliveries for performance scoring (last 90 days of delivery history)
    # Note: Using synthetic shipment IDs that don't reference shipments table to avoid FK constraints
    delivery_data = []
    base_date = date(2026, 9, 19)  # 90 days before Dec 17

    # Prince Family Paper (SHP-101) - problematic supplier with breaches and shortages
    for i in range(30):
        delivery_date = base_date + timedelta(days=i * 3)
        if i % 5 == 0:  # Every 5th delivery has issues
            quantity_delivered = 450  # 50 units short out of 500 (10% missing)
            seal_status = 'BREACHED' if i % 10 == 0 else 'INTACT'
            status = 'DELAYED' if i % 5 == 1 else 'DELIVERED'
        else:
            quantity_delivered = 500
            seal_status = 'INTACT'
            status = 'DELIVERED'

        delivery_data.append((
            "SUP-001", f"SYNTH-101-{i:03d}", "DM-A4-COPY", "Scranton",
            delivery_date.isoformat(), delivery_date.isoformat(),
            500, quantity_delivered, 500 - quantity_delivered, 0,
            seal_status, 7.5, 5.50, status, now
        ))

    # HammerMill Paper (SHP-102) - reliable
    for i in range(25):
        delivery_date = base_date + timedelta(days=i * 3.5)
        delivery_data.append((
            "SUP-002", f"SYNTH-102-{i:03d}", "DM-LTR-PREM", "Philadelphia",
            delivery_date.isoformat(), delivery_date.isoformat(),
            300, 300, 0, 0, 'INTACT', 5.2, 8.75, 'DELIVERED', now
        ))

    # W.B. Mason (SHP-103) - good performance
    for i in range(20):
        delivery_date = base_date + timedelta(days=i * 4)
        delivery_data.append((
            "SUP-003", f"SYNTH-103-{i:03d}", "DM-ENV-BIZ", "Stamford",
            delivery_date.isoformat(), delivery_date.isoformat(),
            500, 500, 0, 0, 'INTACT', 3.8, 0.12, 'DELIVERED', now
        ))

    # Staples Distribution (SHP-104) - mostly good, occasional delays
    for i in range(28):
        delivery_date = base_date + timedelta(days=i * 3)
        if i % 8 == 0:
            status = 'DELAYED'
        else:
            status = 'DELIVERED'

        delivery_data.append((
            "SUP-004", f"SYNTH-104-{i:03d}", "DM-CRD-STCK", "Nashua",
            delivery_date.isoformat(), delivery_date.isoformat(),
            200, 200, 0, 0, 'INTACT', 7.8, 12.00, status, now
        ))

    conn.executemany("""
        INSERT INTO supplier_deliveries (supplier_id, shipment_id, sku, branch, planned_delivery_date, actual_delivery_date,
                                         quantity_ordered, quantity_delivered, quantity_missing, quantity_tampered,
                                         seal_status, lead_time_days, unit_cost, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, delivery_data)

    conn.commit()


def reset_database() -> None:
    """Drop all tables and re-initialize (for testing).

    Drops in correct dependency order to avoid foreign key issues.
    WAL mode may leave -wal/-shm files; re-init cleans up properly.
    """
    with get_connection() as conn:
        conn.executescript("""
            DROP TABLE IF EXISTS bulk_orders;
            DROP TABLE IF EXISTS replenishment_policy;
            DROP TABLE IF EXISTS sku_bulk_rules;
            DROP TABLE IF EXISTS package_scans;
            DROP TABLE IF EXISTS truck_packages;
            DROP TABLE IF EXISTS truck_telemetry;
            DROP TABLE IF EXISTS sync_outbox;
            DROP TABLE IF EXISTS audit_log;
            DROP TABLE IF EXISTS valid_transitions;
            DROP TABLE IF EXISTS stock_adjustments;
            DROP TABLE IF EXISTS shipment_manifest;
            DROP TABLE IF EXISTS inventory_usage;
            DROP TABLE IF EXISTS inventory;
            DROP TABLE IF EXISTS shipment_events;
            DROP TABLE IF EXISTS shipments;
        """)
        conn.commit()
    init_db()


def append_audit_event(entity_type: str, entity_id: str, diff_json: str, actor: str, conn=None) -> str:
    """Append a hash-chained audit log entry (reuses caller conn if provided)."""
    created_at = datetime.utcnow().isoformat() + "Z"

    def _write(c) -> str:
        prev_row = c.execute("SELECT entry_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = prev_row["entry_hash"] if prev_row else ""
        hash_input = f"{prev_hash}{entity_type}{entity_id}{diff_json}{created_at}"
        entry_hash = hashlib.sha256(hash_input.encode()).hexdigest()
        c.execute("""
            INSERT INTO audit_log (entity_type, entity_id, diff_json, actor, created_at, prev_hash, entry_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (entity_type, entity_id, diff_json, actor, created_at, prev_hash, entry_hash))
        return entry_hash

    if conn is not None:
        return _write(conn)
    with get_connection() as own_conn:
        entry_hash = _write(own_conn)
        own_conn.commit()
    return entry_hash


def verify_audit_chain() -> dict:
    """Verify the SHA-256 audit chain integrity.

    Returns dict with: valid (bool), total_entries, broken_at (id or None), details.
    """
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT id, entity_type, entity_id, diff_json, actor, created_at, prev_hash, entry_hash
            FROM audit_log
            ORDER BY id
        """).fetchall()

    if not rows:
        return {"valid": True, "total_entries": 0, "broken_at": None, "details": "Empty audit log"}

    prev_hash = ""
    for i, row in enumerate(rows):
        # Verify prev_hash matches previous entry_hash
        if row["prev_hash"] != prev_hash:
            return {
                "valid": False,
                "total_entries": len(rows),
                "broken_at": row["id"],
                "details": f"prev_hash mismatch at id={row['id']}: expected {prev_hash[:16]}..., got {row['prev_hash'][:16]}..."
            }

        # Verify entry_hash computation
        hash_input = f"{prev_hash}{row['entity_type']}{row['entity_id']}{row['diff_json']}{row['created_at']}"
        expected_hash = hashlib.sha256(hash_input.encode()).hexdigest()
        if row["entry_hash"] != expected_hash:
            return {
                "valid": False,
                "total_entries": len(rows),
                "broken_at": row["id"],
                "details": f"entry_hash mismatch at id={row['id']}: expected {expected_hash[:16]}..., got {row['entry_hash'][:16]}..."
            }

        prev_hash = row["entry_hash"]

    return {
        "valid": True,
        "total_entries": len(rows),
        "broken_at": None,
        "details": f"Chain verified: {len(rows)} entries, final hash {prev_hash[:16]}..."
    }


def get_database_summary() -> dict:
    """Return summary of database table counts."""
    with get_connection() as conn:
        tables = [
            "shipments", "shipment_events", "inventory",
            "inventory_usage", "shipment_manifest", "stock_adjustments",
            "valid_transitions", "audit_log", "sync_outbox",
            "truck_telemetry", "truck_packages", "package_scans",
            # CP3 tables
            "suppliers", "supplier_deliveries", "network_ingest_logs",
            "agent_tasks", "recommended_actions"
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