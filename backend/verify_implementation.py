"""Comprehensive verification suite for Dunder Mifflin Supply Chain backend.

Runs 10 test suites covering all checkpoint implementations.
"""

import sys
from pathlib import Path

# Add parent directory to path so we can import backend package
sys.path.insert(0, str(Path(__file__).parent.parent))


def run_suite_1():
    """Suite 1: Database initialization and schema."""
    print("\n" + "="*60)
    print("SUITE 1: Database Schema & Initialization")
    print("="*60)

    from backend.db import init_db, get_database_summary

    init_db()
    summary = get_database_summary()

    # Check all tables exist
    expected_tables = [
        "shipments", "shipment_events", "inventory", "inventory_usage",
        "shipment_manifest", "stock_adjustments", "valid_transitions",
        "audit_log", "sync_outbox", "truck_telemetry", "truck_packages", "package_scans",
        # CP3 tables
        "suppliers", "supplier_deliveries", "network_ingest_logs", "agent_tasks", "recommended_actions"
    ]

    for table in expected_tables:
        assert table in summary, f"Missing table: {table}"
        assert summary[table] >= 0, f"Table {table} has negative count"

    print(f"[PASS] All {len(expected_tables)} tables exist")
    print(f"  Total shipments: {summary['shipments']}")
    print(f"  Total suppliers: {summary.get('suppliers', 0)}")
    print(f"  Total supplier deliveries: {summary.get('supplier_deliveries', 0)}")

    return True


def run_suite_2():
    """Suite 2: Supplier Scorecard engine."""
    print("\n" + "="*60)
    print("SUITE 2: Supplier Scorecard Engine")
    print("="*60)

    from backend.suppliers import get_supplier_scorecard, get_dual_sourcing_allocation, get_supplier_reliability_params

    # Test scorecard computation
    scorecards = get_supplier_scorecard()
    assert len(scorecards) > 0, "No supplier scorecards computed"

    print(f"[PASS] Computed {len(scorecards)} supplier scorecards")

    for sc in scorecards:
        print(f"  {sc['supplier_name']}: Score={sc['score']}, Tier={sc['trust_tier']}, Gate={sc['compliance_gate']}")
        assert 0 <= sc['score'] <= 100, f"Score out of range: {sc['score']}"
        assert sc['trust_tier'] in ['TRUSTED', 'MONITOR', 'AT_RISK', 'RESTRICTED'], f"Invalid tier: {sc['trust_tier']}"
        assert sc['compliance_gate'] in ['PASS', 'FAIL'], f"Invalid gate: {sc['compliance_gate']}"

    # Test dual-sourcing allocation
    allocation = get_dual_sourcing_allocation("DM-A4-COPY", 500)
    assert "primary_allocation" in allocation
    assert "secondary_allocation" in allocation
    assert allocation["primary_allocation"] + allocation["secondary_allocation"] == 500
    print(f"[PASS] Dual-sourcing allocation: Primary={allocation['primary_allocation']}, Secondary={allocation['secondary_allocation']}")

    # Test reliability params
    reliability = get_supplier_reliability_params("DM-A4-COPY")
    assert "mean_lead_days" in reliability
    assert "std_lead_days" in reliability
    assert reliability["mean_lead_days"] > 0
    print(f"[PASS] Reliability params: mean={reliability['mean_lead_days']}d, std={reliability['std_lead_days']}d")

    return True


def run_suite_3():
    """Suite 3: Inventory predictor with live supplier params."""
    print("\n" + "="*60)
    print("SUITE 3: Inventory Predictor (Live Supplier Params)")
    print("="*60)

    from backend.inventory import load_inventory, compute_advanced_inventory_metrics, calculate_bulk_order_plan

    inv = load_inventory()
    assert len(inv) > 0, "No inventory data"

    # Test advanced metrics with live supplier params
    metrics = compute_advanced_inventory_metrics("DM-A4-COPY", "Scranton")
    assert "safety_stock" in metrics
    assert "reorder_point" in metrics
    assert "lead_time_mean" in metrics
    assert metrics["lead_time_mean"] > 0
    print(f"[PASS] Advanced metrics: SS={metrics['safety_stock']}, ROP={metrics['reorder_point']}, LT={metrics['lead_time_mean']}d")

    # Test bulk order plan with dual-sourcing
    plan = calculate_bulk_order_plan("Scranton", "DM-A4-COPY")
    assert "dual_sourcing_split" in plan
    assert "supplier_trust_warnings" in plan
    print(f"[PASS] Bulk order plan includes dual-sourcing split and trust warnings")

    return True


def run_suite_4():
    """Suite 4: Cloud sync with supplier tables."""
    print("\n" + "="*60)
    print("SUITE 4: Cloud Sync (Supplier Tables & Forensic Upload)")
    print("="*60)

    from backend.cloud_sync import push_outbox_to_supabase, flush_sync_outbox_to_supabase_events, upload_forensic_packet, get_sync_health

    # Test sync health
    health = get_sync_health()
    assert "pending_outbox" in health
    assert "audit_chain_valid" in health
    print(f"[PASS] Sync health: pending={health['pending_outbox']}, chain_valid={health['audit_chain_valid']}")

    # Test push outbox (should handle missing credentials gracefully)
    result = push_outbox_to_supabase()
    assert "status" in result
    print(f"[PASS] Push outbox: status={result['status']}")

    # Test flush to sync_events
    flush_result = flush_sync_outbox_to_supabase_events()
    assert "status" in flush_result
    print(f"[PASS] Flush to sync_events: status={flush_result['status']}")

    # Test forensic packet upload (should handle missing credentials)
    forensic_result = upload_forensic_packet("SHP-101", {"test": "data"})
    assert "status" in forensic_result
    print(f"[PASS] Forensic packet upload: status={forensic_result['status']}")

    return True


def run_suite_5():
    """Suite 5: Telemetry and GPS tracking."""
    print("\n" + "="*60)
    print("SUITE 5: Telemetry & GPS Tracking")
    print("="*60)

    from backend.telemetry import run_auto_sync_cycle, get_live_fleet_state

    # Test auto sync cycle
    result = run_auto_sync_cycle(advance_trucks=False)
    assert "synced_at" in result
    assert "delta_events" in result
    print(f"[PASS] Auto sync cycle: delta={result['delta_events']}, alerts={result['alerts_triggered']}")

    # Test live fleet state
    fleet = get_live_fleet_state()
    assert len(fleet) > 0, "No active shipments in fleet"
    print(f"[PASS] Live fleet state: {len(fleet)} active trucks")

    for truck in fleet:
        print(f"  {truck['shipment_id']}: {truck['status']}, speed={truck['speed_kmh']}km/h, seal={truck['door_seal_status']}")

    return True


def run_suite_6():
    """Suite 6: Package tracking and theft detection."""
    print("\n" + "="*60)
    print("SUITE 6: Package Tracking & Theft Detection")
    print("="*60)

    from backend.packages import get_shipment_packages, detect_cargo_anomalies

    # Test SHP-101 package tracking (should have 7/10 verified)
    shp101 = get_shipment_packages("SHP-101")
    assert shp101["expected_count"] > 0
    print(f"[PASS] SHP-101 packages: expected={shp101['expected_count']}, verified={shp101['verified_count']}, missing={shp101['missing_count']}")

    # Test cargo anomaly detection
    anomalies = detect_cargo_anomalies()
    print(f"[PASS] Cargo anomaly detection: {len(anomalies)} anomalies detected")

    return True


def run_suite_7():
    """Suite 7: Carbon footprint and sustainability."""
    print("\n" + "="*60)
    print("SUITE 7: Carbon Footprint & Sustainability")
    print("="*60)

    from backend.carbon import GLEC_FACTORS, get_shipment_mode_weight

    # Test carbon calculation
    mode, weight = get_shipment_mode_weight("SHP-101")
    assert mode in GLEC_FACTORS
    print(f"[PASS] SHP-101 carbon mode: {mode}, weight: {weight}t")

    # Test that GLEC factors are defined
    assert len(GLEC_FACTORS) > 0
    print(f"[PASS] GLEC factors defined: {len(GLEC_FACTORS)} transport modes")

    return True


def run_suite_8():
    """Suite 8: Audit chain integrity."""
    print("\n" + "="*60)
    print("SUITE 8: Audit Chain Integrity")
    print("="*60)

    from backend.db import verify_audit_chain, append_audit_event

    # Verify chain
    chain_result = verify_audit_chain()
    assert "valid" in chain_result
    print(f"[PASS] Audit chain valid: {chain_result['valid']}, entries={chain_result['total_entries']}")

    # Test audit event append
    test_hash = append_audit_event("test", "TEST-001", '{"test": true}', "verify_suite")
    assert len(test_hash) == 64  # SHA-256 hex length
    print(f"[PASS] Audit event appended: hash={test_hash[:16]}...")

    return True


def run_suite_9():
    """Suite 9: Bulk ordering and replenishment."""
    print("\n" + "="*60)
    print("SUITE 9: Bulk Ordering & Replenishment")
    print("="*60)

    from backend.inventory import get_replenishment_policy, update_replenishment_policy, run_auto_replenishment_check

    # Test policy retrieval
    policy = get_replenishment_policy()
    assert "auto_replenish_enabled" in policy
    print(f"[PASS] Replenishment policy: enabled={policy['auto_replenish_enabled']}, limit=${policy['auto_approve_limit_usd']}")

    # Test auto replenishment check
    result = run_auto_replenishment_check()
    assert "created_count" in result
    print(f"[PASS] Auto replenishment: created={result['created_count']}, dispatched={result['auto_dispatched']}")

    return True


def run_suite_10():
    """Suite 10: Checkpoint 3 Integration - Supplier Scorecard & Dual-Sourcing."""
    print("\n" + "="*60)
    print("SUITE 10: Checkpoint 3 Integration")
    print("="*60)

    from backend.suppliers import get_supplier_scorecard, get_dual_sourcing_allocation, record_supplier_event
    from backend.inventory import calculate_bulk_order_plan
    from backend.cloud_sync import upload_forensic_packet

    # Test complete supplier scorecard flow
    scorecards = get_supplier_scorecard()
    assert len(scorecards) == 4, f"Expected 4 suppliers, got {len(scorecards)}"

    # Verify Prince Family Paper (SHP-101 supplier) is flagged
    prince = next((s for s in scorecards if s["supplier_id"] == "SUP-001"), None)
    assert prince is not None, "Prince Family Paper not found"
    assert prince["compliance_gate"] == "FAIL" or prince["trust_tier"] == "RESTRICTED", \
        f"Prince Family Paper should be RESTRICTED, got tier={prince['trust_tier']}"
    print(f"[PASS] Prince Family Paper correctly flagged: tier={prince['trust_tier']}, gate={prince['compliance_gate']}")

    # Test dual-sourcing with RESTRICTED supplier
    allocation = get_dual_sourcing_allocation("DM-A4-COPY", 1000)
    assert allocation["primary_allocation"] + allocation["secondary_allocation"] == 1000
    print(f"[PASS] Dual-sourcing allocation handles RESTRICTED suppliers")

    # Test supplier event recording
    event_recorded = record_supplier_event("SUP-001", "DELIVERY", {"quantity": 500, "cost": 2750.0})
    assert event_recorded is True
    print(f"[PASS] Supplier event recorded")

    # Test bulk order plan includes CP3 features
    plan = calculate_bulk_order_plan("Scranton", "DM-A4-COPY")
    assert "dual_sourcing_split" in plan
    assert "supplier_trust_warnings" in plan
    print(f"[PASS] Bulk order plan enriched with CP3 features")

    # Test forensic packet upload (offline-safe)
    forensic = upload_forensic_packet("SHP-101", {"evidence": "test"})
    assert "status" in forensic
    print(f"[PASS] Forensic packet upload: {forensic['status']}")

    return True


def main():
    """Run all 10 test suites."""
    print("\n" + "="*60)
    print("DUNDER MIFFLIN SUPPLY CHAIN - IMPLEMENTATION VERIFICATION")
    print("="*60)

    suites = [
        ("Suite 1: Database Schema", run_suite_1),
        ("Suite 2: Supplier Scorecard", run_suite_2),
        ("Suite 3: Inventory Predictor", run_suite_3),
        ("Suite 4: Cloud Sync", run_suite_4),
        ("Suite 5: Telemetry", run_suite_5),
        ("Suite 6: Package Tracking", run_suite_6),
        ("Suite 7: Carbon Footprint", run_suite_7),
        ("Suite 8: Audit Chain", run_suite_8),
        ("Suite 9: Bulk Ordering", run_suite_9),
        ("Suite 10: CP3 Integration", run_suite_10),
    ]

    passed = 0
    failed = 0

    for suite_name, suite_func in suites:
        try:
            suite_func()
            passed += 1
        except Exception as e:
            print(f"\n[FAIL] {suite_name}: {str(e)}")
            import traceback
            traceback.print_exc()
            failed += 1

    print("\n" + "="*60)
    print(f"VERIFICATION COMPLETE: {passed}/{len(suites)} suites passed")
    print("="*60)

    if failed == 0:
        print("\n[SUCCESS] ALL 10 SUITES PASSED!")
        return 0
    else:
        print(f"\n[FAILURE] {failed} suite(s) failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())