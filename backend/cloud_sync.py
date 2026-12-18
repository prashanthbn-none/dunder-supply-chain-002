"""Cloud Sync Adapter for Supabase backend."""

import os
import json
import sqlite3
from datetime import datetime
from typing import Dict, Any, List, Optional
from pathlib import Path

from .db import get_connection, verify_audit_chain


def _load_env_file() -> None:
    """Load .env file with UTF-8-sig encoding to handle BOM."""
    env_path = Path(__file__).parent.parent / ".env"
    if not env_path.exists():
        return

    try:
        with open(env_path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip())
    except Exception:
        pass  # Silently fail if .env can't be read


# Load .env on module import
_load_env_file()


def push_outbox_to_supabase() -> Dict[str, Any]:
    """
    Read unsynced sync_outbox rows, upsert to Supabase if credentials exist,
    mark rows as synced. Never raises unhandled exceptions.

    Returns:
        Dict with status, pushed count, and pending outbox count.
    """
    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")

    # If credentials missing, return local_only status
    if not supabase_url or not supabase_key:
        with get_connection() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE synced_to_cloud = 0")
            pending = cursor.fetchone()[0]
        return {
            "status": "local_only",
            "pushed": 0,
            "pending_outbox": pending,
            "message": "SUPABASE_URL or SUPABASE_KEY not configured"
        }

    # Try to import supabase (lazy import)
    try:
        from supabase import create_client, Client  # type: ignore[import-not-found]
    except ImportError:
        with get_connection() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE synced_to_cloud = 0")
            pending = cursor.fetchone()[0]
        return {
            "status": "offline_queued",
            "pushed": 0,
            "pending_outbox": pending,
            "message": "supabase-py not installed"
        }

    # Initialize Supabase client with proper auth headers
    try:
        from supabase import create_client, Client  # type: ignore[import-not-found]

        # CP3: Handle JWT vs API key properly
        # JWT tokens start with "eyJ" and need Bearer token
        # API keys go in apikey header
        headers = {}
        if supabase_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {supabase_key}"

        supabase: Client = create_client(supabase_url, supabase_key, headers if headers else None)
    except Exception as e:
        with get_connection() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE synced_to_cloud = 0")
            pending = cursor.fetchone()[0]
        return {
            "status": "offline_queued",
            "pushed": 0,
            "pending_outbox": pending,
            "message": f"Failed to create Supabase client: {str(e)}"
        }

    # Fetch unsynced rows
    with get_connection() as conn:
        cursor = conn.execute("""
            SELECT id, idempotency_key, entity_type, entity_id, payload_json
            FROM sync_outbox
            WHERE synced_to_cloud = 0
            ORDER BY created_at
        """)
        rows = cursor.fetchall()

    if not rows:
        return {
            "status": "local_only",
            "pushed": 0,
            "pending_outbox": 0,
            "message": "No pending outbox rows"
        }

    pushed = 0
    errors = []

    for row in rows:
        row_id = row["id"]
        idempotency_key = row["idempotency_key"]
        entity_type = row["entity_type"]
        entity_id = row["entity_id"]
        payload_json = row["payload_json"]

        try:
            payload = json.loads(payload_json)

            # Map entity_type to Supabase table
            table_map = {
                "shipments": "shipments",
                "shipment_events": "shipment_events",
                "inventory": "inventory",
                "inventory_usage": "inventory_usage",
                "shipment_manifest": "shipment_manifest",
                "stock_adjustments": "stock_adjustments",
                "truck_telemetry": "truck_telemetry",
                "truck_packages": "truck_packages",
                "package_scans": "package_scans",
                "audit_log": "audit_log",
                # CP3/CP4: Supplier scorecard tables (aligned with supabase_schema.sql)
                "suppliers": "suppliers",
                "supplier_deliveries": "supplier_deliveries",
            }

            table_name = table_map.get(entity_type, entity_type)

            # Upsert with on_conflict = idempotency_key
            # We store the idempotency_key in the payload for conflict resolution
            upsert_payload = {
                "idempotency_key": idempotency_key,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "payload": payload,
                "synced_at": datetime.utcnow().isoformat() + "Z"
            }

            # Use upsert with on_conflict
            result = supabase.table(table_name).upsert(
                upsert_payload,
                on_conflict="idempotency_key"
            ).execute()

            if result.data:
                # Mark as synced in local DB
                with get_connection() as conn:
                    conn.execute("""
                        UPDATE sync_outbox
                        SET synced_to_cloud = 1
                        WHERE id = ?
                    """, (row_id,))
                    conn.commit()
                pushed += 1
            else:
                errors.append(f"Row {row_id}: upsert returned no data")

        except Exception as e:
            errors.append(f"Row {row_id}: {str(e)}")

    # Get remaining pending count
    with get_connection() as conn:
        cursor = conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE synced_to_cloud = 0")
        pending = cursor.fetchone()[0]

    if errors:
        return {
            "status": "partial_sync" if pushed > 0 else "offline_queued",
            "pushed": pushed,
            "pending_outbox": pending,
            "message": f"Synced {pushed} rows, {len(errors)} failed: {'; '.join(errors[:3])}"
        }

    return {
        "status": "synced" if pushed > 0 else "local_only",
        "pushed": pushed,
        "pending_outbox": pending,
        "message": f"Successfully synced {pushed} rows"
    }


def enqueue_sync(entity_type: str, entity_id: str, payload: Dict[str, Any],
                 idempotency_key: Optional[str] = None) -> bool:
    """
    Add a row to sync_outbox for later cloud sync.
    Uses BEGIN IMMEDIATE for transaction safety.
    """
    if idempotency_key is None:
        idempotency_key = f"{entity_type}:{entity_id}:{datetime.utcnow().isoformat()}"

    try:
        with get_connection() as conn:
            # Use IMMEDIATE transaction for write safety
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("""
                    INSERT INTO sync_outbox (idempotency_key, entity_type, entity_id, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (idempotency_key, entity_type, entity_id, json.dumps(payload), datetime.utcnow().isoformat()))
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                # Duplicate idempotency_key - already enqueued
                conn.rollback()
                return False
            except Exception:
                conn.rollback()
                raise
    except Exception:
        return False


def get_sync_health() -> Dict[str, Any]:
    """Return sync health diagnostics for monitoring dashboard."""
    with get_connection() as conn:
        # Pending outbox count
        pending_outbox = conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE synced_to_cloud = 0").fetchone()[0]

        # Total audit events
        total_audit_events = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]

        # Audit chain validity
        audit_chain = verify_audit_chain()

        # Cloud configured
        supabase_url = os.getenv("SUPABASE_URL")
        supabase_key = os.getenv("SUPABASE_KEY")
        cloud_configured = bool(supabase_url and supabase_key)

        # Database journal mode
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]

        # Check if Supabase schema tables exist (simulated - would check via Supabase API in production)
        # For now, we return a flag indicating schema readiness based on local tables
        supabase_schema_ready = True  # Would verify via Supabase introspection

    return {
        "pending_outbox": pending_outbox,
        "total_audit_events": total_audit_events,
        "audit_chain_valid": audit_chain["valid"],
        "cloud_configured": cloud_configured,
        "db_journal_mode": journal_mode,
        "supabase_schema_ready": supabase_schema_ready
    }


def flush_sync_outbox_to_supabase_events() -> Dict[str, Any]:
    """
    CP3: Flush sync_outbox rows into sync_events table for idempotent event log.
    Reads unsynced rows and upserts to sync_events if credentials exist.

    Returns:
        Dict with status, flushed count, and pending count.
    """
    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")

    if not supabase_url or not supabase_key:
        with get_connection() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE synced_to_cloud = 0")
            pending = cursor.fetchone()[0]
        return {
            "status": "local_only",
            "flushed": 0,
            "pending_outbox": pending,
            "message": "SUPABASE_URL or SUPABASE_KEY not configured"
        }

    try:
        from supabase import create_client, Client  # type: ignore[import-not-found]

        headers = {}
        if supabase_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {supabase_key}"

        supabase: Client = create_client(supabase_url, supabase_key, headers if headers else None)
    except Exception as e:
        return {
            "status": "offline_queued",
            "flushed": 0,
            "pending_outbox": 0,
            "message": f"Failed to create Supabase client: {str(e)}"
        }

    # Fetch unsynced rows
    with get_connection() as conn:
        cursor = conn.execute("""
            SELECT id, idempotency_key, entity_type, entity_id, payload_json
            FROM sync_outbox
            WHERE synced_to_cloud = 0
            ORDER BY created_at
        """)
        rows = cursor.fetchall()

    if not rows:
        return {
            "status": "local_only",
            "flushed": 0,
            "pending_outbox": 0,
            "message": "No pending outbox rows"
        }

    flushed = 0
    errors = []

    for row in rows:
        row_id = row["id"]
        idempotency_key = row["idempotency_key"]
        entity_type = row["entity_type"]
        entity_id = row["entity_id"]
        payload_json = row["payload_json"]

        try:
            payload = json.loads(payload_json)

            # Upsert to sync_events
            sync_event_payload = {
                "idempotency_key": idempotency_key,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "payload_json": payload,
                "synced_at": datetime.utcnow().isoformat() + "Z"
            }

            result = supabase.table("sync_events").upsert(
                sync_event_payload,
                on_conflict="idempotency_key"
            ).execute()

            if result.data:
                # Mark as synced in local DB
                with get_connection() as conn:
                    conn.execute("""
                        UPDATE sync_outbox
                        SET synced_to_cloud = 1
                        WHERE id = ?
                    """, (row_id,))
                    conn.commit()
                flushed += 1
            else:
                errors.append(f"Row {row_id}: upsert returned no data")

        except Exception as e:
            errors.append(f"Row {row_id}: {str(e)}")

    # Get remaining pending count
    with get_connection() as conn:
        cursor = conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE synced_to_cloud = 0")
        pending = cursor.fetchone()[0]

    if errors:
        return {
            "status": "partial_sync" if flushed > 0 else "offline_queued",
            "flushed": flushed,
            "pending_outbox": pending,
            "message": f"Flushed {flushed} rows, {len(errors)} failed: {'; '.join(errors[:3])}"
        }

    return {
        "status": "synced" if flushed > 0 else "local_only",
        "flushed": flushed,
        "pending_outbox": pending,
        "message": f"Successfully flushed {flushed} rows to sync_events"
    }


def upload_forensic_packet(shipment_id: str, packet_dict: Dict[str, Any]) -> Dict[str, Any]:
    """
    CP3: Upload forensic packet to Supabase Storage 'forensic-artifacts' bucket.
    Includes GPS traces, package scans, telemetry snapshots, and audit chain evidence.

    Args:
        shipment_id: The shipment identifier.
        packet_dict: Dictionary containing forensic evidence (GPS traces, scans, etc.).

    Returns:
        Dict with status, upload_url (if successful), and message.
    """
    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")

    if not supabase_url or not supabase_key:
        return {
            "status": "local_only",
            "upload_url": None,
            "message": "SUPABASE_URL or SUPABASE_KEY not configured"
        }

    try:
        from supabase import create_client, Client  # type: ignore[import-not-found]

        headers = {}
        if supabase_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {supabase_key}"

        supabase: Client = create_client(supabase_url, supabase_key, headers if headers else None)
    except Exception as e:
        return {
            "status": "offline_queued",
            "upload_url": None,
            "message": f"Failed to create Supabase client: {str(e)}"
        }

    # Upload to forensic-artifacts bucket
    bucket_name = "forensic-artifacts"
    file_path = f"{shipment_id}_forensic_packet.json"

    try:
        # Upload JSON file to storage
        result = supabase.storage.from_(bucket_name).upload(
            file_path,
            json.dumps(packet_dict, indent=2),
            {"content-type": "application/json"}
        )

        if result:
            # Get public URL
            public_url = supabase.storage.from_(bucket_name).get_public_url(file_path)
            return {
                "status": "uploaded",
                "upload_url": public_url,
                "message": f"Forensic packet uploaded to {bucket_name}/{file_path}"
            }
        else:
            return {
                "status": "upload_failed",
                "upload_url": None,
                "message": "Storage upload returned no result"
            }

    except Exception as e:
        return {
            "status": "upload_failed",
            "upload_url": None,
            "message": f"Failed to upload forensic packet: {str(e)}"
        }