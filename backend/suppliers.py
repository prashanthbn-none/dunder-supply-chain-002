"""Supplier scorecard and dual-sourcing allocation for Dunder Mifflin Supply Chain.

Implements Checkpoint 3: Dynamic Supplier Scorecard with compliance gating and
trust-tier-based allocation for resilience.
"""

from .db import get_connection
from datetime import datetime
import json


def get_supplier_scorecard(supplier_id: str = None) -> dict:
    """Compute 0-100 weighted scorecard for suppliers.

    Scoring weights:
    - OTIF (On-Time In-Full): 35%
    - Lead-Time Reliability: 25%
    - Quality & Cargo Integrity: 25% (penalized by SHP-101 breaches)
    - Commercial & ESG: 15%

    Compliance gate: Unresolved breach or >=20% missing boxes -> RESTRICTED.

    Returns:
        dict with keys: score, trust_tier, compliance_gate, metrics (breakdown).
        If supplier_id is None, returns scorecard for all suppliers.
    """
    with get_connection() as conn:
        if supplier_id:
            suppliers = conn.execute(
                "SELECT * FROM suppliers WHERE supplier_id = ?", (supplier_id,)
            ).fetchall()
        else:
            suppliers = conn.execute("SELECT * FROM suppliers").fetchall()

        if not suppliers:
            return {} if supplier_id else {}

        scorecards = []
        for supplier in suppliers:
            sup_id = supplier["supplier_id"]

            # Fetch delivery history for last 90 days
            deliveries = conn.execute("""
                SELECT * FROM supplier_deliveries
                WHERE supplier_id = ?
                  AND actual_delivery_date >= date('now', '-90 days')
            """, (sup_id,)).fetchall()

            if not deliveries:
                continue

            total_deliveries = len(deliveries)

            # 1. OTIF Score (35%): On-time deliveries / total deliveries
            on_time_deliveries = sum(1 for d in deliveries if d["lead_time_days"] <= 7.0)
            otif_score = (on_time_deliveries / total_deliveries) * 100

            # 2. Lead-Time Reliability (25%): Based on variance and consistency
            lead_times = [d["lead_time_days"] for d in deliveries if d["lead_time_days"] is not None]
            if lead_times:
                avg_lead = sum(lead_times) / len(lead_times)
                variance = sum((lt - avg_lead) ** 2 for lt in lead_times) / len(lead_times)
                std_dev = variance ** 0.5
                # Lower std dev = higher reliability (max 100 for std_dev=0, min 0 for std_dev>=5)
                lead_time_score = max(0, 100 - (std_dev / 5) * 100)
            else:
                lead_time_score = 50.0

            # 3. Quality & Cargo Integrity (25%): Seal integrity and missing/tampered goods
            breaches = sum(1 for d in deliveries if d["seal_status"] == "BREACHED")
            missing_total = sum(d["quantity_missing"] for d in deliveries)
            tampered_total = sum(d["quantity_tampered"] for d in deliveries)
            total_ordered = sum(d["quantity_ordered"] for d in deliveries)

            breach_penalty = (breaches / total_deliveries) * 50  # 50% penalty per breach rate
            missing_penalty = (missing_total / total_ordered) * 100 if total_ordered > 0 else 0
            tampered_penalty = (tampered_total / total_ordered) * 100 if total_ordered > 0 else 0

            quality_score = max(0, 100 - breach_penalty - missing_penalty - tampered_penalty)

            # 4. Commercial & ESG (15%): Price competitiveness and emission factor
            base_price = supplier["base_unit_price"]
            esg_factor = supplier["esg_emission_factor"]

            # Price score: lower price = higher score (normalized to 0-100, $5.50 = 50, $0.12 = 100)
            if base_price <= 5.50:
                price_score = 100
            elif base_price >= 12.00:
                price_score = 0
            else:
                price_score = 100 - ((base_price - 5.50) / (12.00 - 5.50)) * 100

            # ESG score: lower emission factor = higher score (0.15 = 100, 0.35 = 0)
            if esg_factor <= 0.15:
                esg_score = 100
            elif esg_factor >= 0.35:
                esg_score = 0
            else:
                esg_score = 100 - ((esg_factor - 0.15) / (0.35 - 0.15)) * 100

            commercial_score = (price_score * 0.6) + (esg_score * 0.4)

            # Weighted overall score
            overall_score = (
                (otif_score * 0.35) +
                (lead_time_score * 0.25) +
                (quality_score * 0.25) +
                (commercial_score * 0.15)
            )

            # Compliance Gate: Unresolved breach or >=20% missing boxes -> RESTRICTED
            compliance_gate = "PASS"
            if breaches > 0 or missing_penalty >= 20:
                compliance_gate = "FAIL"

            # Trust Tier assignment
            if compliance_gate == "FAIL":
                trust_tier = "RESTRICTED"
            elif overall_score >= 85:
                trust_tier = "TRUSTED"
            elif overall_score >= 70:
                trust_tier = "MONITOR"
            elif overall_score >= 55:
                trust_tier = "AT_RISK"
            else:
                trust_tier = "RESTRICTED"

            scorecards.append({
                "supplier_id": sup_id,
                "supplier_name": supplier["supplier_name"],
                "score": round(overall_score, 2),
                "trust_tier": trust_tier,
                "compliance_gate": compliance_gate,
                "metrics": {
                    "otif_score": round(otif_score, 2),
                    "lead_time_score": round(lead_time_score, 2),
                    "quality_score": round(quality_score, 2),
                    "commercial_score": round(commercial_score, 2),
                    "breaches": breaches,
                    "missing_boxes": missing_total,
                    "tampered_boxes": tampered_total,
                    "total_deliveries": total_deliveries
                }
            })

        if supplier_id:
            return scorecards[0] if scorecards else {}
        else:
            return scorecards


def get_dual_sourcing_allocation(sku: str, total_qty: int) -> dict:
    """Split allocation between primary and secondary supplier based on trust tiers.

    Allocation logic:
    - If both TRUSTED: 60/40 split (primary/secondary)
    - If primary TRUSTED, secondary MONITOR: 70/30
    - If primary TRUSTED, secondary AT_RISK: 80/20
    - If primary RESTRICTED: 0/100 (all to secondary)
    - If secondary RESTRICTED: 100/0 (all to primary)

    Returns:
        dict with primary_allocation, secondary_allocation, and rationale.
    """
    with get_connection() as conn:
        # Find suppliers for this SKU (get top 2 by delivery frequency)
        suppliers = conn.execute("""
            SELECT supplier_id, COUNT(*) as delivery_count
            FROM supplier_deliveries
            WHERE sku = ?
            GROUP BY supplier_id
            ORDER BY delivery_count DESC
            LIMIT 2
        """, (sku,)).fetchall()

        if len(suppliers) < 2:
            return {
                "primary_allocation": 0,
                "secondary_allocation": total_qty,
                "primary_supplier_id": None,
                "secondary_supplier_id": suppliers[0]["supplier_id"] if suppliers else None,
                "rationale": "Only one supplier available for this SKU"
            }

        primary_id = suppliers[0]["supplier_id"]
        secondary_id = suppliers[1]["supplier_id"]

        # Get scorecards for both
        primary_score = get_supplier_scorecard(primary_id)
        secondary_score = get_supplier_scorecard(secondary_id)

        if not primary_score or not secondary_score:
            return {
                "primary_allocation": total_qty,
                "secondary_allocation": 0,
                "primary_supplier_id": primary_id,
                "secondary_supplier_id": secondary_id,
                "rationale": "Unable to compute scorecards"
            }

        primary_tier = primary_score["trust_tier"]
        secondary_tier = secondary_score["trust_tier"]

        # Apply allocation rules
        if primary_tier == "RESTRICTED":
            primary_alloc = 0
            secondary_alloc = total_qty
            rationale = "Primary supplier RESTRICTED (compliance failure) - 100% to secondary"
        elif secondary_tier == "RESTRICTED":
            primary_alloc = total_qty
            secondary_alloc = 0
            rationale = "Secondary supplier RESTRICTED (compliance failure) - 100% to primary"
        elif primary_tier == "TRUSTED" and secondary_tier == "TRUSTED":
            primary_alloc = int(total_qty * 0.6)
            secondary_alloc = total_qty - primary_alloc
            rationale = "Both TRUSTED - 60/40 split for resilience"
        elif primary_tier == "TRUSTED" and secondary_tier == "MONITOR":
            primary_alloc = int(total_qty * 0.7)
            secondary_alloc = total_qty - primary_alloc
            rationale = "Primary TRUSTED, secondary MONITOR - 70/30 split"
        elif primary_tier == "TRUSTED" and secondary_tier == "AT_RISK":
            primary_alloc = int(total_qty * 0.8)
            secondary_alloc = total_qty - primary_alloc
            rationale = "Primary TRUSTED, secondary AT_RISK - 80/20 split"
        else:
            # Default: 70/30 for unknown combinations
            primary_alloc = int(total_qty * 0.7)
            secondary_alloc = total_qty - primary_alloc
            rationale = "Default allocation - 70/30 split"

        return {
            "primary_allocation": primary_alloc,
            "secondary_allocation": secondary_alloc,
            "primary_supplier_id": primary_id,
            "secondary_supplier_id": secondary_id,
            "primary_tier": primary_tier,
            "secondary_tier": secondary_tier,
            "rationale": rationale
        }


def get_supplier_reliability_params(sku: str) -> dict:
    """Compute live reliability parameters (mean_lead_days, std_lead_days) for inventory safety stock.

    These replace hardcoded lead_time_days with supplier-specific statistics.

    Returns:
        dict with mean_lead_days, std_lead_days, and supplier_id.
    """
    with get_connection() as conn:
        # Find primary supplier for this SKU
        supplier = conn.execute("""
            SELECT supplier_id FROM supplier_deliveries
            WHERE sku = ?
            GROUP BY supplier_id
            ORDER BY COUNT(*) DESC
            LIMIT 1
        """, (sku,)).fetchone()

        if not supplier:
            # Fallback to defaults if no supplier data
            return {
                "mean_lead_days": 7.0,
                "std_lead_days": 2.0,
                "supplier_id": None
            }

        sup_id = supplier["supplier_id"]

        # Compute lead time statistics for last 90 days
        deliveries = conn.execute("""
            SELECT lead_time_days FROM supplier_deliveries
            WHERE supplier_id = ? AND sku = ? AND lead_time_days IS NOT NULL
              AND actual_delivery_date >= date('now', '-90 days')
        """, (sup_id, sku)).fetchall()

        if not deliveries:
            return {
                "mean_lead_days": 7.0,
                "std_lead_days": 2.0,
                "supplier_id": sup_id
            }

        lead_times = [d["lead_time_days"] for d in deliveries]
        mean_lead = sum(lead_times) / len(lead_times)
        variance = sum((lt - mean_lead) ** 2 for lt in lead_times) / len(lead_times)
        std_dev = variance ** 0.5

        return {
            "mean_lead_days": round(mean_lead, 2),
            "std_lead_days": round(std_dev, 2),
            "supplier_id": sup_id
        }


def record_supplier_event(supplier_id: str, event_type: str, metrics_dict: dict) -> bool:
    """Record a supplier event (delivery, breach, quality issue) into the audit trail.

    Args:
        supplier_id: The supplier identifier.
        event_type: Type of event (DELIVERY, BREACH, QUALITY_ISSUE, etc.).
        metrics_dict: Dictionary of metrics to record (quantity, cost, etc.).

    Returns:
        True if event recorded successfully, False otherwise.
    """
    try:
        with get_connection() as conn:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            # Log to agent_tasks queue for async processing
            conn.execute("""
                INSERT INTO agent_tasks (task_type, payload_json, priority, status, scheduled_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                "SUPPLIER_EVENT",
                json.dumps({"supplier_id": supplier_id, "event_type": event_type, **metrics_dict}),
                5,  # Medium priority
                "PENDING",
                now,
                now
            ))

            conn.commit()
        return True
    except Exception:
        return False