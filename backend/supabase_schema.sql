-- Supabase Production Schema for Dunder Mifflin Supply Chain
-- Run this in Supabase SQL Editor to create cloud tables with RLS and Realtime

-- ============================================================
-- sync_events: Idempotent event log for all entity changes
-- ============================================================
CREATE TABLE IF NOT EXISTS sync_events (
    id BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Index for efficient lookups
CREATE INDEX IF NOT EXISTS idx_sync_events_entity ON sync_events(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_sync_events_created ON sync_events(created_at DESC);

-- ============================================================
-- truck_telemetry_mirror: Live GPS telemetry replicated from edge
-- ============================================================
CREATE TABLE IF NOT EXISTS truck_telemetry_mirror (
    id BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    shipment_id TEXT NOT NULL,
    truck_id TEXT NOT NULL,
    driver_name TEXT NOT NULL,
    lat DOUBLE PRECISION NOT NULL,
    lon DOUBLE PRECISION NOT NULL,
    speed_kmh DOUBLE PRECISION NOT NULL,
    heading_deg DOUBLE PRECISION NOT NULL,
    door_seal_status TEXT NOT NULL DEFAULT 'INTACT',
    gps_signal_ok INTEGER NOT NULL DEFAULT 1,
    inside_geofence INTEGER NOT NULL DEFAULT 0,
    cross_track_km DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    dwell_minutes DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    detention_burn_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    recorded_at TIMESTAMPTZ NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Indexes for fleet map queries
CREATE INDEX IF NOT EXISTS idx_telemetry_shipment ON truck_telemetry_mirror(shipment_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_latest ON truck_telemetry_mirror(shipment_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_geofence ON truck_telemetry_mirror(inside_geofence, recorded_at DESC);

-- ============================================================
-- audit_log_mirror: Tamper-evident audit chain replicated from edge
-- ============================================================
CREATE TABLE IF NOT EXISTS audit_log_mirror (
    id BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    diff_json JSONB NOT NULL,
    actor TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Index for chain verification
CREATE INDEX IF NOT EXISTS idx_audit_chain ON audit_log_mirror(entity_type, entity_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_hash ON audit_log_mirror(entry_hash);

-- ============================================================
-- Row Level Security (RLS) Policies
-- ============================================================
-- IMPORTANT: Realtime silently drops updates without a SELECT policy!
-- We must explicitly grant SELECT for Realtime to work.

-- sync_events
ALTER TABLE sync_events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON sync_events FROM anon, authenticated;
GRANT SELECT, INSERT ON sync_events TO anon, authenticated;
CREATE POLICY "Allow read sync_events" ON sync_events FOR SELECT USING (true);
CREATE POLICY "Allow insert sync_events" ON sync_events FOR INSERT WITH CHECK (true);

-- truck_telemetry_mirror
ALTER TABLE truck_telemetry_mirror ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON truck_telemetry_mirror FROM anon, authenticated;
GRANT SELECT, INSERT ON truck_telemetry_mirror TO anon, authenticated;
CREATE POLICY "Allow read telemetry" ON truck_telemetry_mirror FOR SELECT USING (true);
CREATE POLICY "Allow insert telemetry" ON truck_telemetry_mirror FOR INSERT WITH CHECK (true);

-- audit_log_mirror
ALTER TABLE audit_log_mirror ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON audit_log_mirror FROM anon, authenticated;
GRANT SELECT, INSERT ON audit_log_mirror TO anon, authenticated;
CREATE POLICY "Allow read audit" ON audit_log_mirror FOR SELECT USING (true);
CREATE POLICY "Allow insert audit" ON audit_log_mirror FOR INSERT WITH CHECK (true);

-- ============================================================
-- Supabase Realtime Publication
-- ============================================================
-- Add tables to supabase_realtime publication for live WebSocket CDC
-- Note: Tables must have REPLICA IDENTITY FULL for UPDATE/DELETE to work in Realtime

ALTER TABLE sync_events REPLICA IDENTITY FULL;
ALTER TABLE truck_telemetry_mirror REPLICA IDENTITY FULL;
ALTER TABLE audit_log_mirror REPLICA IDENTITY FULL;

-- ============================================================
-- CHECKPOINT 3: Supplier Scorecard Tables (Cloud Sync)
-- ============================================================

CREATE TABLE IF NOT EXISTS suppliers_mirror (
    id BIGSERIAL PRIMARY KEY,
    supplier_id TEXT NOT NULL UNIQUE,
    supplier_name TEXT NOT NULL,
    base_unit_price DOUBLE PRECISION NOT NULL,
    esg_emission_factor DOUBLE PRECISION NOT NULL,
    contact_email TEXT,
    contact_phone TEXT,
    address TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS supplier_deliveries_mirror (
    id BIGSERIAL PRIMARY KEY,
    supplier_id TEXT NOT NULL,
    shipment_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    branch TEXT NOT NULL,
    planned_delivery_date DATE NOT NULL,
    actual_delivery_date DATE,
    quantity_ordered INTEGER NOT NULL,
    quantity_delivered INTEGER NOT NULL,
    quantity_missing INTEGER NOT NULL DEFAULT 0,
    quantity_tampered INTEGER NOT NULL DEFAULT 0,
    seal_status TEXT NOT NULL DEFAULT 'INTACT',
    lead_time_days DOUBLE PRECISION,
    unit_cost DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Indexes for supplier scorecard queries
CREATE INDEX IF NOT EXISTS idx_supplier_deliveries_supplier ON supplier_deliveries_mirror(supplier_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_supplier_deliveries_shipment ON supplier_deliveries_mirror(shipment_id);

-- RLS for supplier tables
ALTER TABLE suppliers_mirror ENABLE ROW LEVEL SECURITY;
ALTER TABLE supplier_deliveries_mirror ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON suppliers_mirror FROM anon, authenticated;
REVOKE ALL ON supplier_deliveries_mirror FROM anon, authenticated;

GRANT SELECT ON suppliers_mirror TO anon, authenticated;
GRANT SELECT ON supplier_deliveries_mirror TO anon, authenticated;

CREATE POLICY "Allow read suppliers" ON suppliers_mirror FOR SELECT USING (true);
CREATE POLICY "Allow read supplier_deliveries" ON supplier_deliveries_mirror FOR SELECT USING (true);

-- Only add if not already in publication (idempotent)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_publication_tables
        WHERE pubname = 'supabase_realtime' AND tablename = 'sync_events'
    ) THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE sync_events;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_publication_tables
        WHERE pubname = 'supabase_realtime' AND tablename = 'truck_telemetry_mirror'
    ) THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE truck_telemetry_mirror;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_publication_tables
        WHERE pubname = 'supabase_realtime' AND tablename = 'audit_log_mirror'
    ) THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE audit_log_mirror;
    END IF;
END $$;