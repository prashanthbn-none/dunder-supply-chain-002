"""Networks FastAPI Cloud Ingestion Gateway for Dunder Mifflin Supply Chain.

Implements Checkpoint 4: Edge-to-Cloud Smart Warehouse & Supply Chain Gateway with
rate limiting, dual authentication, and live telemetry/warehouse/supplier ingestion.
"""

import os
import json
import hmac
import hashlib
import time
from datetime import datetime
from typing import Dict, Any, Optional
from collections import defaultdict

from fastapi import FastAPI, HTTPException, Depends, Request, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from backend.db import get_connection, init_db
from backend.cloud_sync import get_sync_health, flush_sync_outbox_to_supabase_events
from backend.telemetry import get_live_fleet_state, simulate_detour
from backend.optimizer import (
    run_smart_warehouse_monitor,
    ingest_warehouse_sensor_event,
    optimize_distribution_plan,
    optimize_delivery_route,
)
from backend.suppliers import record_supplier_event, get_supplier_scorecard

# Ensure DB is initialized
init_db()

# FastAPI app
app = FastAPI(
    title="Dunder Mifflin Edge-to-Cloud Smart Warehouse & Supply Chain Gateway",
    version="1.0.0",
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rate limiting (in-memory sliding window)
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "60"))
rate_limit_store: Dict[str, list] = defaultdict(list)

# API key from environment
GATEWAY_API_KEY = os.getenv("GATEWAY_API_KEY", "dm-edge-2026")


def _check_rate_limit(client_key: str) -> bool:
    """Check if client has exceeded rate limit using sliding window."""
    now = time.time()
    window_start = now - 60  # 60-second window

    # Remove old entries
    rate_limit_store[client_key] = [t for t in rate_limit_store[client_key] if t > window_start]

    # Check limit
    if len(rate_limit_store[client_key]) >= RATE_LIMIT_PER_MIN:
        return False

    # Add current request
    rate_limit_store[client_key].append(now)
    return True


def _verify_api_key(x_api_key: Optional[str] = Header(None)) -> bool:
    """Verify API key from X-API-Key header."""
    return x_api_key == GATEWAY_API_KEY


def _verify_hmac_signature(request_body: bytes, x_signature_256: Optional[str] = Header(None)) -> bool:
    """Verify HMAC-SHA256 signature from X-Signature-256 header."""
    if not x_signature_256:
        return False

    # Compute expected signature
    expected = hmac.new(GATEWAY_API_KEY.encode(), request_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, x_signature_256)


async def verify_auth(request: Request) -> bool:
    """Dual auth dependency: accept EITHER X-API-Key OR X-Signature-256 HMAC."""
    # Check API key
    api_key = request.headers.get("X-API-Key")
    if _verify_api_key(api_key):
        return True

    # Check HMAC signature
    body = await request.body()
    signature = request.headers.get("X-Signature-256")
    if _verify_hmac_signature(body, signature):
        return True

    raise HTTPException(status_code=401, detail="Invalid authentication credentials")


# Pydantic models
class TelemetryIngestRequest(BaseModel):
    shipment_id: str
    truck_id: str
    driver_name: str
    lat: float
    lon: float
    speed_kmh: float
    heading_deg: float
    door_seal_status: str = "INTACT"


class WarehouseSensorRequest(BaseModel):
    branch: str
    sku: str
    delta_qty: int
    sensor_id: str = "RFID-DOCK-01"
    reason: str = "Automated shelf scan"


class SupplierEventRequest(BaseModel):
    supplier_id: str
    event_type: str
    metrics: Dict[str, Any]


# Endpoints

@app.get("/api/v1/network/health")
async def health_check():
    """Public health check endpoint."""
    # Get sync health
    sync_health = get_sync_health()

    # Get network ingest logs count
    with get_connection() as conn:
        ingest_count = conn.execute("SELECT COUNT(*) FROM network_ingest_logs").fetchone()[0]

    return {
        "status": "healthy",
        "gateway": "Dunder Mifflin Edge-to-Cloud Smart Warehouse & Supply Chain Gateway",
        "sync_health": sync_health,
        "network_ingest_logs": ingest_count,
        "edge_offline_failover": "ready",
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }


@app.post("/api/v1/telemetry/ingest")
async def ingest_telemetry(request: TelemetryIngestRequest, req: Request, authenticated: bool = Depends(verify_auth)):
    """Ingest truck GPS/speed/seal telemetry."""
    client_key = req.headers.get("X-API-Key", "unknown")

    # Check rate limit
    if not _check_rate_limit(client_key):
        raise HTTPException(status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"})

    # Update telemetry in database
    now = datetime.utcnow().isoformat() + "Z"

    with get_connection() as conn:
        # Check if truck already has telemetry for this shipment
        existing = conn.execute(
            "SELECT id FROM truck_telemetry WHERE shipment_id = ? ORDER BY id DESC LIMIT 1",
            (request.shipment_id,)
        ).fetchone()

        if existing:
            # Update existing record
            conn.execute("""
                UPDATE truck_telemetry
                SET truck_id = ?, driver_name = ?, lat = ?, lon = ?, speed_kmh = ?,
                    heading_deg = ?, door_seal_status = ?, gps_signal_ok = 1,
                    inside_geofence = 0, cross_track_km = 0.0, dwell_minutes = 0, recorded_at = ?
                WHERE id = ?
            """, (
                request.truck_id,
                request.driver_name,
                request.lat,
                request.lon,
                request.speed_kmh,
                request.heading_deg,
                request.door_seal_status,
                now,
                existing[0],
            ))
        else:
            # Insert new record
            conn.execute("""
                INSERT INTO truck_telemetry
                (shipment_id, truck_id, driver_name, lat, lon, speed_kmh, heading_deg,
                 door_seal_status, gps_signal_ok, inside_geofence, cross_track_km, dwell_minutes, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 0.0, 0, ?)
            """, (
                request.shipment_id,
                request.truck_id,
                request.driver_name,
                request.lat,
                request.lon,
                request.speed_kmh,
                request.heading_deg,
                request.door_seal_status,
                now,
            ))

        # Log to network_ingest_logs
        conn.execute("""
            INSERT INTO network_ingest_logs
            (source, payload_json, status, records_processed, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            "telemetry_gateway",
            json.dumps(request.dict()),
            "SUCCESS",
            1,
            now,
        ))

        conn.commit()

    # Trigger non-blocking cloud sync
    try:
        flush_sync_outbox_to_supabase_events()
    except Exception:
        pass  # Non-blocking

    return {
        "status": "success",
        "shipment_id": request.shipment_id,
        "message": "Telemetry ingested successfully",
        "timestamp": now,
    }


@app.post("/api/v1/warehouse/sensor")
async def ingest_sensor(request: WarehouseSensorRequest, req: Request, authenticated: bool = Depends(verify_auth)):
    """Ingest RFID/IoT warehouse sensor event."""
    client_key = req.headers.get("X-API-Key", "unknown")

    # Check rate limit
    if not _check_rate_limit(client_key):
        raise HTTPException(status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"})

    # Call optimizer to ingest sensor event
    result = ingest_warehouse_sensor_event(
        branch=request.branch,
        sku=request.sku,
        delta_qty=request.delta_qty,
        sensor_id=request.sensor_id,
        reason=request.reason,
    )

    # Log to network_ingest_logs
    now = datetime.utcnow().isoformat() + "Z"
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO network_ingest_logs
            (source, payload_json, status, records_processed, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            "warehouse_sensor_gateway",
            json.dumps(request.dict()),
            "SUCCESS" if result["success"] else "FAILED",
            1,
            now,
        ))
        conn.commit()

    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error", "Sensor ingestion failed"))

    return {
        "status": "success",
        "event": result["event"],
        "updated_stock": result["updated_stock"],
        "alert_status": result["alert_status"],
        "recommended_action": result["recommended_action"],
        "timestamp": now,
    }


@app.get("/api/v1/optimizer/distribution")
async def get_distribution_plan(priority: str = "balanced", authenticated: bool = Depends(verify_auth)):
    """Get optimized multi-stop distribution plan."""
    client_key = "optimizer"

    # Check rate limit
    if not _check_rate_limit(client_key):
        raise HTTPException(status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"})

    result = optimize_distribution_plan(priority=priority)

    return {
        "status": "success",
        "plan": result,
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }


@app.post("/api/v1/webhooks/supplier-event")
async def supplier_webhook(request: SupplierEventRequest, req: Request, authenticated: bool = Depends(verify_auth)):
    """Ingest supplier event webhook."""
    client_key = req.headers.get("X-API-Key", "unknown")

    # Check rate limit
    if not _check_rate_limit(client_key):
        raise HTTPException(status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"})

    # Record supplier event
    success = record_supplier_event(
        supplier_id=request.supplier_id,
        event_type=request.event_type,
        metrics_dict=request.metrics,
    )

    # Log to network_ingest_logs
    now = datetime.utcnow().isoformat() + "Z"
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO network_ingest_logs
            (source, payload_json, status, records_processed, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            "supplier_webhook_gateway",
            json.dumps(request.dict()),
            "SUCCESS" if success else "FAILED",
            1,
            now,
        ))
        conn.commit()

    # Get updated scorecard
    scorecard = get_supplier_scorecard(request.supplier_id)

    return {
        "status": "success" if success else "failed",
        "supplier_id": request.supplier_id,
        "event_type": request.event_type,
        "scorecard": scorecard,
        "timestamp": now,
    }


@app.post("/api/v1/network/replay-outbox")
async def replay_outbox(authenticated: bool = Depends(verify_auth)):
    """Replay sync_outbox to Supabase sync_events."""
    client_key = "replay"

    # Check rate limit
    if not _check_rate_limit(client_key):
        raise HTTPException(status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"})

    result = flush_sync_outbox_to_supabase_events()

    # Get updated health
    health = get_sync_health()

    return {
        "status": result["status"],
        "flushed": result["flushed"],
        "pending_outbox": health["pending_outbox"],
        "message": result.get("message", ""),
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }


@app.get("/demo", response_class=HTMLResponse)
async def demo_page():
    """Sleek mobile HTML stage-demo trigger page."""
    html_content = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Dunder Mifflin Smart Warehouse Demo</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            min-height: 100vh;
            padding: 20px;
            color: #333;
        }
        .container {
            max-width: 600px;
            margin: 0 auto;
        }
        h1 {
            color: white;
            text-align: center;
            margin-bottom: 10px;
            font-size: 24px;
        }
        .subtitle {
            color: rgba(255,255,255,0.9);
            text-align: center;
            margin-bottom: 30px;
            font-size: 14px;
        }
        .btn {
            display: block;
            width: 100%;
            padding: 16px;
            margin-bottom: 12px;
            background: white;
            border: none;
            border-radius: 12px;
            font-size: 16px;
            font-weight: 600;
            cursor: pointer;
            transition: transform 0.2s, box-shadow 0.2s;
            box-shadow: 0 4px 6px rgba(0,0,0,0.1);
        }
        .btn:hover {
            transform: translateY(-2px);
            box-shadow: 0 6px 12px rgba(0,0,0,0.15);
        }
        .btn:active {
            transform: translateY(0);
        }
        .btn-primary { background: #4ade80; color: white; }
        .btn-warning { background: #fbbf24; color: white; }
        .btn-danger { background: #f87171; color: white; }
        .btn-info { background: #60a5fa; color: white; }
        .btn-success { background: #34d399; color: white; }
        .output {
            background: white;
            border-radius: 12px;
            padding: 20px;
            margin-top: 20px;
            box-shadow: 0 4px 6px rgba(0,0,0,0.1);
            display: none;
        }
        .output.show { display: block; }
        .output h3 {
            margin-bottom: 10px;
            color: #667eea;
        }
        .output pre {
            background: #f3f4f6;
            padding: 12px;
            border-radius: 8px;
            overflow-x: auto;
            font-size: 12px;
            line-height: 1.5;
        }
        .status {
            display: inline-block;
            padding: 4px 12px;
            border-radius: 20px;
            font-size: 12px;
            font-weight: 600;
            margin-bottom: 10px;
        }
        .status-success { background: #d1fae5; color: #065f46; }
        .status-error { background: #fee2e2; color: #991b1b; }
    </style>
</head>
<body>
    <div class="container">
        <h1>🏢 Dunder Mifflin Smart Warehouse</h1>
        <p class="subtitle">Edge-to-Cloud Supply Chain Optimizer Demo</p>

        <button class="btn btn-primary" onclick="rfidDrop()">
            📦 Smart Warehouse RFID Stock Drop (Scranton)
        </button>

        <button class="btn btn-warning" onclick="runOptimizer()">
            🚚 Run Multi-Stop Route Optimizer
        </button>

        <button class="btn btn-danger" onclick="triggerDetour()">
            ⚠️ Trigger Harrisburg Detour Telemetry
        </button>

        <button class="btn btn-info" onclick="supplierWebhook()">
            📋 Log Supplier Late Webhook
        </button>

        <button class="btn btn-success" onclick="replayOutbox()">
            ☁️ Replay Edge Outbox to Supabase
        </button>

        <div class="output" id="output">
            <h3>Response</h3>
            <div id="status"></div>
            <pre id="response"></pre>
        </div>
    </div>

    <script>
        const API_KEY = 'dm-edge-2026';
        const BASE_URL = window.location.origin;

        async function makeRequest(endpoint, method = 'GET', body = null) {
            const output = document.getElementById('output');
            const status = document.getElementById('status');
            const response = document.getElementById('response');

            output.classList.add('show');
            status.innerHTML = '<span class="status status-success">Loading...</span>';
            response.textContent = 'Processing request...';

            try {
                const headers = {
                    'X-API-Key': API_KEY,
                    'Content-Type': 'application/json'
                };

                const options = { method, headers };
                if (body) options.body = JSON.stringify(body);

                const res = await fetch(`${BASE_URL}${endpoint}`, options);
                const data = await res.json();

                if (res.ok) {
                    status.innerHTML = '<span class="status status-success">✓ Success</span>';
                } else {
                    status.innerHTML = '<span class="status status-error">✗ Error</span>';
                }

                response.textContent = JSON.stringify(data, null, 2);
            } catch (error) {
                status.innerHTML = '<span class="status status-error">✗ Network Error</span>';
                response.textContent = error.message;
            }
        }

        function rfidDrop() {
            makeRequest('/api/v1/warehouse/sensor', 'POST', {
                branch: 'Scranton',
                sku: 'DM-A4-COPY',
                delta_qty: -100,
                sensor_id: 'RFID-DOCK-DEMO',
                reason: 'Demo shelf depletion'
            });
        }

        function runOptimizer() {
            makeRequest('/api/v1/optimizer/distribution?priority=balanced');
        }

        function triggerDetour() {
            makeRequest('/api/v1/telemetry/ingest', 'POST', {
                shipment_id: 'SHP-103',
                truck_id: 'TRK-103',
                driver_name: 'Demo Driver',
                lat: 40.2732,
                lon: -76.8867,
                speed_kmh: 45.0,
                heading_deg: 315.0,
                door_seal_status: 'INTACT'
            });
        }

        function supplierWebhook() {
            makeRequest('/api/v1/webhooks/supplier-event', 'POST', {
                supplier_id: 'SUP-001',
                event_type: 'DELIVERY_DELAY',
                metrics: {
                    delay_days: 3,
                    reason: 'Weather delay',
                    quantity: 500
                }
            });
        }

        function replayOutbox() {
            makeRequest('/api/v1/network/replay-outbox', 'POST');
        }
    </script>
</body>
</html>"""
    return HTMLResponse(content=html_content)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)