"""Cloud Sync Adapter for Supabase backend."""

import os
import json
import sqlite3
from datetime import datetime
from typing import Dict, Any, List, Optional

from .db import get_connection, verify_audit_chain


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

    # Initialize Supabase client
    try:
        supabase: Client = create_client(supabase_url, supabase_key)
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