"""Capability bridge. Day 1 is a session simulation seeded by read-only backend queries."""

import hashlib
import json
import math
import statistics
import time
from datetime import date, datetime, timedelta
from statistics import NormalDist

import pandas as pd
import streamlit as st

from backend import db, inventory, shipments

MODES = {"Rail (US diesel avg)": 22, "Truckload Dry Van": 93, "LTL Dry Van": 218, "Air Freight": 602}
INCIDENTS = {
    "Harrisburg Detour": ("telemetry", "simulate_detour", "Detour"),
    "Mid-Route Theft": ("packages", "simulate_midroute_theft", "Theft"),
    "Covert Cargo-Tractor Split": ("packages", "simulate_cargo_split", "Cargo Split"),
    "GPS Blackout": ("telemetry", "simulate_gps_blackout", "Blackout"),
    "GPS Spoofing >150 km/h": ("telemetry", "simulate_gps_spoofing", "Spoofing"),
    "Highway Dwell": ("telemetry", "simulate_highway_dwell", "Dwell"),
}
DEFAULT_POLICY = dict(
    id=1,
    auto_replenish_enabled=True,
    prefer_interbranch_rebalance=False,
    consolidate_bulk_orders=True,
    auto_approve_limit_usd=5000.0,
    updated_at=None,
)


class ContractError(RuntimeError):
    pass


def now():
    return datetime.now().isoformat(timespec="seconds")


def state():
    if "_tower" not in st.session_state:
        st.session_state["_tower"] = dict(
            trucks={}, history={}, audit=[], orders=[], stock={}, policy=DEFAULT_POLICY.copy(), tick=0
        )
    return st.session_state["_tower"]


def digest(entry):
    return hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode()).hexdigest()


def log(entity, action, **details):
    chain = state()["audit"]
    item = dict(
        timestamp=now(),
        entity=entity,
        action=action,
        details=details,
        previous=chain[-1]["hash"] if chain else "0" * 64,
    )
    chain.append(dict(item, hash=digest(item)))


def verify_audit_chain():
    chain = state()["audit"]
    previous = "0" * 64
    for i, entry in enumerate(chain):
        if entry["previous"] != previous or entry["hash"] != digest(
            {k: v for k, v in entry.items() if k != "hash"}
        ):
            return dict(valid=False, total_entries=len(chain), broken_at=i, details="Session hash mismatch")
        previous = entry["hash"]
    return dict(valid=True, total_entries=len(chain), broken_at=None, details="Session only")


def get_sync_health():
    with db.get_connection() as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0].upper()
    chain = verify_audit_chain()
    return dict(
        db_journal_mode=journal,
        pending_outbox=0,
        total_audit_events=chain["total_entries"],
        audit_chain_valid=chain["valid"],
        cloud_configured=False,
        supabase_schema_ready=False,
    )


def distance(a, b):
    x, y = map(math.radians, a)
    u, v = map(math.radians, b)
    h = math.sin((u - x) / 2) ** 2 + math.cos(x) * math.cos(u) * math.sin((v - y) / 2) ** 2
    return 12742 * math.asin(min(1, math.sqrt(h)))


def interpolate(a, b, fraction):
    return [x + (y - x) * fraction for x, y in zip(a, b)]


def point(place):
    return getattr(shipments, "LOCATION_COORDS", {}).get(place)


def seed():
    s = state()
    df = shipments.load_shipments()
    lines = inventory.load_shipment_manifest().to_dict("records")
    costs = {(r.branch, r.sku): r.unit_cost for r in inventory.load_inventory().itertuples()}
    s["lines"], s["costs"] = lines, costs
    for i, row in enumerate(df.to_dict("records")):
        sid = row["id"]
        if sid in s["trucks"]:
            continue
        origin, dest = row["from"], row["to"]
        a, b = point(origin), point(dest)
        loaded = [l for l in lines if l.get("shipment_id") == sid]
        # Synthetic custody example when Day 1 has no package scans.
        if sid == "SHP-101":
            sku = next((k for site, k in costs if site == dest), "DEMO")
            loaded = [dict(sku=sku, quantity=500, branch=dest)]
        boxes = []
        for line in loaded:
            remaining = int(line.get("quantity", 0))
            while remaining > 0:
                qty = min(50, remaining)
                pid = f"{sid}-B{len(boxes) + 1:03}"
                boxes.append(
                    dict(
                        package_id=pid,
                        sku=line["sku"],
                        units_per_box=qty,
                        rfid_tag="RF-" + pid,
                        branch=line["branch"],
                        unit_value_usd=costs.get((line["branch"], line["sku"]), 0),
                    )
                )
                remaining -= qty
        delivered = row["status"] == "Delivered"
        pos = b if delivered else point(row.get("current_location")) or a
        truck = dict(
            shipment_id=sid,
            truck_id=f"DM-{i + 201}",
            driver=["J. Reed", "S. Chen", "A. Carter", "R. Patel"][i % 4],
            mode=list(MODES)[i % 4],
            origin=origin,
            destination=dest,
            status=row["status"],
            boxes=boxes,
            position=pos,
            planned=[a, b] if a and b else [],
            speed_kmh=0,
            heading_deg=0,
            dwell_minutes=0,
            cross_track_km=0,
            seal="INTACT",
            gps="OK",
            spoofing=False,
            flags=[],
            km=distance(a, pos) if a and pos else 0,
        )
        s["trucks"][sid] = truck
        s["history"][sid] = []
        log(sid, "Origin dock sealed", boxes=len(boxes), origin=origin)
        if sid == "SHP-101":
            truck["seal"] = "BREACHED"
            truck["flags"].append("Theft")
            for box in boxes[:3]:
                box["lost"] = True
        advance(truck, False)


def advance(t, move):
    sid, flags = t["shipment_id"], t["flags"]
    pos, end = t["position"], point(t["destination"])
    if not pos or not end:
        return
    delivered = t["status"] == "Delivered"
    stalled = delivered or t["status"] == "Missing" or "Dwell" in flags or "Blackout" in flags
    speed = 0 if stalled else 36 if t["status"] == "Delayed" else 76
    target = t.get("via") or end
    if move and speed:
        # One 5-second demo tick models 5 minutes of travel.
        step = min(1, speed / 12 / max(0.001, distance(pos, target)))
        new = interpolate(pos, target, step)
        t["km"] += distance(pos, new)
        t["heading_deg"] = (
            math.degrees(math.atan2((new[1] - pos[1]) * math.cos(math.radians(pos[0])), new[0] - pos[0]))
            % 360
        )
        t["position"] = pos = new
        if step == 1:
            t.pop("via", None)
        if distance(pos, end) <= 15 and not t.get("via"):
            t.update(status="Delivered", position=end)
            delivered, speed = True, 0
            log(
                sid,
                "Geofence arrival · verified boxes received",
                units=sum(b["units_per_box"] for b in t["boxes"] if not b.get("lost")),
            )
    if "Dwell" in flags and move:
        t["dwell_minutes"] += 5
    remaining = distance(pos, end) if not t.get("via") else distance(pos, target) + distance(target, end)
    if t["planned"]:
        a, b = t["planned"]
        delta = [j - i for i, j in zip(a, b)]
        fraction = sum((x - y) * d for x, y, d in zip(pos, a, delta)) / max(
            0.000001, sum(d * d for d in delta)
        )
        t["cross_track_km"] = distance(pos, interpolate(a, b, max(0, min(1, fraction))))
    t.update(
        speed_kmh=speed,
        eta="Delivered" if delivered else f"{math.ceil(60 * remaining / speed)} min" if speed else "STALLED",
        detention_usd=t["dwell_minutes"] * 1.25,
    )
    history = state()["history"][sid]
    if not delivered or not history or not history[-1]["inside_geofence"]:
        history.append(
            dict(
                recorded_at=now(),
                heading_deg=t["heading_deg"],
                dwell_minutes=t["dwell_minutes"],
                inside_geofence=distance(pos, end) <= 15,
                lat=pos[0],
                lon=pos[1],
                speed_kmh=speed,
                cross_track_km=t["cross_track_km"],
                door_seal_status=t["seal"],
                gps_signal_ok=int(t["gps"] == "OK"),
            )
        )
        del history[:-500]


def simulate(label, shipment_id):
    if LIVE:
        return _simulators[label](shipment_id=shipment_id)
    flag = INCIDENTS[label][2]
    t = state()["trucks"].get(shipment_id)
    if not t or t["status"] == "Delivered":
        raise ContractError("Select an active simulated shipment.")
    if flag in t["flags"]:
        raise ContractError("This incident is already active.")
    if flag in ("Theft", "Cargo Split") and not any(not box.get("lost") for box in t["boxes"]):
        raise ContractError("Select a truck with verified boxes on its manifest.")
    t["flags"].append(flag)
    if flag == "Dwell":
        t["dwell_minutes"] = 45
    if flag == "Detour":
        t["via"] = [40.2732, -76.8867]
        if t["status"] == "Missing":
            t["status"] = "Delayed"
    if flag in ("Theft", "Cargo Split"):
        t["seal"] = "BREACHED"
        count = 3 if flag == "Theft" else max(1, len(t["boxes"]) // 3)
        for box in [b for b in t["boxes"] if not b.get("lost")][:count]:
            box["lost"] = True
        if flag == "Cargo Split" and t["position"]:
            t["pallet"] = [t["position"][0] + 0.08, t["position"][1] - 0.12]
    if flag == "Blackout":
        t["gps"] = "BLACKOUT"
    if flag == "Spoofing":
        t["spoofing"] = True
    advance(t, False)
    log(shipment_id, label, missing=[b["package_id"] for b in t["boxes"] if b.get("lost")])
    return dict(success=True, message=f"{shipment_id} · {label} applied")


def get_shipment_packages(shipment_id):
    t = state()["trucks"][shipment_id]
    dock = t["status"] == "Delivered"
    rows = []
    for b in t["boxes"]:
        lost = b.get("lost", False)
        pos = (t.get("pallet") if lost else t["position"]) or (None, None)
        rows.append(
            dict(
                package_id=b["package_id"],
                sku=b["sku"],
                units_per_box=b["units_per_box"],
                weight_kg=b["units_per_box"] * 2.5,
                unit_value_usd=b["unit_value_usd"],
                rfid_tag=b["rfid_tag"],
                expected_status="Received" if dock else "Verified",
                current_status="Missing" if lost else "Received" if dock else "Verified",
                last_checkpoint="Seal breach" if lost else t["destination"] if dock else "In transit",
                updated_at=state()["history"][shipment_id][-1]["recorded_at"]
                if state()["history"][shipment_id]
                else None,
                pallet_lat=pos[0],
                pallet_lon=pos[1],
            )
        )
    missing = [b for b in rows if b["current_status"] == "Missing"]
    return dict(
        shipment_id=shipment_id,
        origin=t["origin"],
        destination=t["destination"],
        shipment_status=t["status"],
        expected_count=len(rows),
        verified_count=len(rows) - len(missing),
        missing_count=len(missing),
        tampered_count=0,
        loss_units=sum(b["units_per_box"] for b in missing),
        loss_value_usd=sum(b["units_per_box"] * b["unit_value_usd"] for b in missing),
        seal_status=t["seal"],
        custody_stage="COMPROMISED" if missing else "RECEIVED" if dock else "IN_TRANSIT",
        packages=rows,
        scan_timeline=[
            dict(timestamp=e["timestamp"], action=e["action"])
            for e in state()["audit"]
            if e["entity"] == shipment_id
        ],
    )


def get_truck_playback_history(shipment_id):
    return state()["history"][shipment_id]


def activity(t):
    return sum(b["units_per_box"] for b in t["boxes"]) * 0.0025 * t["km"]


def get_live_fleet_state():
    if not state()["trucks"]:
        seed()
    rows = []
    for sid, t in state()["trucks"].items():
        p = get_shipment_packages(sid)
        flags = t["flags"]
        lat, lon = t["position"] or (None, None)
        rows.append(
            dict(
                shipment_id=sid,
                truck_id=t["truck_id"],
                driver_name=t["driver"],
                status=t["status"],
                lat=lat,
                lon=lon,
                speed_kmh=t["speed_kmh"],
                heading_deg=t["heading_deg"],
                eta_hours=float(t["eta"].split()[0]) / 60 if t.get("speed_kmh") else None,
                stalled_flag=t.get("eta") == "STALLED",
                door_seal_status=t["seal"],
                gps_signal_ok=int(t["gps"] == "OK"),
                cross_track_km=t["cross_track_km"],
                dwell_minutes=t["dwell_minutes"],
                detour_flag=int("Detour" in flags),
                theft_flag=int("Theft" in flags),
                highway_dwell_flag=int("Dwell" in flags),
                packages_verified=p["verified_count"],
                packages_expected=p["expected_count"],
                planned_path=[list(reversed(pt)) for pt in t["planned"]],
                actual_path=[[r["lon"], r["lat"]] for r in get_truck_playback_history(sid)],
                co2e_kg=emissions(t["mode"], activity(t), False),
            )
        )
    return rows


def detect_cargo_anomalies():
    rows = []
    for sid, t in state()["trucks"].items():
        checks = [
            (t["status"] == "Missing", "MISSING_IN_TRANSIT", "Shipment missing"),
            (t["seal"] == "BREACHED", "UNAUTHORIZED_SEAL_BREACH", "Door seal compromised"),
            ("Theft" in t["flags"], "SUSPECTED_PILFERAGE", "Unverified boxes"),
            ("Blackout" in t["flags"], "GPS_BLACKOUT_HIJACK_RISK", "GPS unavailable"),
            ("pallet" in t, "CARGO_TRACTOR_SPLIT", "Pallet beacon separated"),
        ]
        for active, code, description in checks:
            if active:
                row = dict(
                    shipment_id=sid,
                    anomaly_type=code,
                    severity="Critical",
                    description=description,
                    detected_at=next(
                        e["timestamp"] for e in reversed(state()["audit"]) if e["entity"] == sid
                    ),
                )
                if code == "CARGO_TRACTOR_SPLIT":
                    row["separation_km"] = distance(t["position"], t["pallet"])
                rows.append(row)
    return rows


def export_forensic_incident_packet(shipment_id):
    summary = get_shipment_packages(shipment_id)
    chain = verify_audit_chain()
    packet = dict(
        packet_version="session-1",
        generated_at=now(),
        shipment_id=shipment_id,
        packages=summary.pop("packages"),
        scan_timeline=summary.pop("scan_timeline"),
        shipment_summary=summary,
        detected_anomalies=[r for r in detect_cargo_anomalies() if r["shipment_id"] == shipment_id],
        recent_telemetry=get_truck_playback_history(shipment_id)[-25:],
        audit_log_slice=[e for e in state()["audit"] if e["entity"] == shipment_id],
        audit_chain_valid=chain["valid"],
        audit_chain_details=chain["details"],
    )
    return dict(packet, packet_sha256=digest(packet))


def get_warehouse_geofences():
    risks = {}
    for item in state()["items"].values():
        branch = item["branch"]
        if item["stock_on_hand"] <= item["safety_stock"]:
            risks[branch] = "Critical"
    return [
        dict(branch=b, lat=point(b)[0], lon=point(b)[1], radius_m=15000.0, risk_level=risks.get(b, "Healthy"))
        for b in ("Scranton", "Nashua", "Utica", "Albany", "Stamford")
    ]


def get_active_exceptions():
    alerts = []
    for sid, t in state()["trucks"].items():
        flags = t["flags"] + ([t["status"]] if t["status"] in ("Missing", "Delayed") else [])
        if flags:
            p = get_shipment_packages(sid)
            alerts.append(
                dict(
                    severity="Critical" if p["missing_count"] or "Missing" in flags else "Warning",
                    category="Shipment",
                    entity_id=sid,
                    title=" · ".join(flags),
                    detail=p["custody_stage"],
                    impact_score_usd=p["loss_value_usd"] + t.get("detention_usd", 0),
                    days_cover_impact=None,
                    target_page="Orders",
                )
            )
    return sorted(alerts, key=lambda a: -a["impact_score_usd"])


def flag_eta_anomalies(shipment_ids=None, z_threshold=3.0):
    return pd.DataFrame(
        [
            dict(shipment_id=sid)
            for sid, t in state()["trucks"].items()
            if (shipment_ids is None or sid in shipment_ids) and (t["spoofing"] or t.get("eta") == "STALLED")
        ],
        columns=["shipment_id"],
    )


def compute_advanced_inventory_metrics(
    sku, branch, lead_time_mean=7.0, lead_time_std=1.5, service_level=0.95
):
    s = state()
    key = (sku, branch)
    item = s["items"][key]
    demand = item["burn_rate"]
    series = s["usage"].get(key, [])
    std = statistics.pstdev(series) if series else 0
    positive = [v for v in series if v > 0]
    adi = len(series) / max(1, len(positive))
    errors = [abs(v - statistics.mean(series[max(0, i - 7) : i])) for i, v in enumerate(series) if i]
    dv = lead_time_mean * std**2
    lv = (demand * lead_time_std) ** 2
    z = NormalDist().inv_cdf(service_level)
    safety = math.ceil(z * math.sqrt(dv + lv))
    hand = item["stock_on_hand"] + s["stock"].get(key, 0)
    incoming = 0
    for line in s["lines"]:
        if (line["sku"], line["branch"]) != key or line["received_to_inventory"]:
            continue
        t = s["trucks"][line["shipment_id"]]
        units = min(
            line["quantity"],
            sum(
                b["units_per_box"]
                for b in t["boxes"]
                if b["sku"] == sku and b["branch"] == branch and not b.get("lost")
            ),
        )
        if t["status"] == "Delivered":
            hand += units
        elif t["status"] == "In Transit":
            incoming += units
    incoming += sum(o["allocations"].get(branch, 0) for o in get_bulk_orders("DISPATCHED") if o["sku"] == sku)
    return dict(
        sku=sku,
        branch=branch,
        inventory_position=hand + incoming,
        on_hand=hand,
        reliable_on_order=incoming,
        allocated=0,
        safety_stock=safety,
        reorder_point=math.ceil(demand * lead_time_mean + safety),
        avg_daily_demand=demand,
        demand_std=std,
        lead_time_mean=lead_time_mean,
        lead_time_std=lead_time_std,
        service_level=service_level,
        z_score=z,
        demand_variance_pct=100 * dv / max(0.00001, dv + lv),
        lead_time_variance_pct=100 * lv / max(0.00001, dv + lv),
        wape=100 * sum(errors) / max(1, sum(series[1:])),
        mae=statistics.mean(errors) if errors else 0,
        is_intermittent=adi >= 1.32,
        adi=adi,
        cv2=statistics.pvariance(positive) / statistics.mean(positive) ** 2 if positive else 0,
        units_analyzed=len(series),
    )


def get_replenishment_policy():
    return state()["policy"].copy()


def update_replenishment_policy(**policy):
    state()["policy"].update({k: v for k, v in policy.items() if v is not None}, updated_at=now())
    log("policy", "Updated", **policy)
    return get_replenishment_policy()


def calculate_bulk_order_plan(branch, sku):
    m = compute_advanced_inventory_metrics(sku=sku, branch=branch)
    item = state()["items"][sku, branch]
    cost = item["unit_cost"]
    demand = m["avg_daily_demand"]
    eoq = math.sqrt(2 * 365 * demand * 75 / max(0.01, 0.2 * cost))
    gap = m["reorder_point"] - m["inventory_position"]
    qty = 50 * math.ceil(max(200, eoq, gap + 1) / 50)
    tiers = [
        dict(tier=i, min_units=n, unit_price=cost * f)
        for i, n, f in [(1, 0, 1), (2, 500, 0.95), (3, 1000, 0.9)]
    ]
    tier = [t for t in tiers if qty >= t["min_units"]][-1]
    price = tier["unit_price"]
    cover = (m["inventory_position"] + qty) / max(0.1, demand)
    return dict(
        branch=branch,
        sku=sku,
        item_name=item["item_name"],
        primary_supplier=item["primary_supplier"],
        inventory_position=m["inventory_position"],
        reorder_point=m["reorder_point"],
        needs_reorder=gap >= 0,
        eoq_units=eoq,
        moq_units=200,
        pallet_size=50,
        recommended_units=qty,
        pallets=qty // 50,
        tier_applied=tier["tier"],
        unit_price_usd=price,
        base_unit_price_usd=cost,
        total_cost_usd=qty * price,
        tier_savings_usd=qty * (cost - price),
        projected_days_of_cover=cover,
        overstock_warning=cover > 45,
        tiers=tiers,
    )


def get_sawtooth_series(sku, branch, horizon_days=21):
    m = compute_advanced_inventory_metrics(sku=sku, branch=branch)
    lot = calculate_bulk_order_plan(sku=sku, branch=branch)["recommended_units"]
    stock = m["inventory_position"]
    rop = m["reorder_point"]
    lead = int(m["lead_time_mean"])
    series = []
    start = due = None
    for day in range(horizon_days + 1):
        event = ""
        if day == due:
            stock += lot
            due = None
            event = "Receipt"
        if stock <= rop and due is None:
            if start is None:
                start = day
            due = day + lead
            event = "Reorder"
        series.append(
            dict(day=day, date=(date.today() + timedelta(days=day)).isoformat(), stock=stock, event=event)
        )
        stock = max(0, stock - m["avg_daily_demand"])
    start = horizon_days if start is None else start
    return dict(
        sku=sku,
        branch=branch,
        series=series,
        rop=rop,
        safety_stock=m["safety_stock"],
        current_stock=m["inventory_position"],
        avg_daily_demand=m["avg_daily_demand"],
        lead_time_window=dict(start_day=start, end_day=start + lead, rop=rop, safety_stock=m["safety_stock"]),
    )


def grouped_plans(sku=None, pool=True):
    groups = {}
    for product, site in state()["items"]:
        if sku is not None and product != sku:
            continue
        plan = calculate_bulk_order_plan(branch=site, sku=product)
        if plan["needs_reorder"]:
            groups.setdefault((product, plan["primary_supplier"], None if pool else site), []).append(plan)
    return groups.values()


def combine(plans, distance_km):
    first = plans[0]
    allocations = {p["branch"]: p["recommended_units"] for p in plans}
    qty = sum(allocations.values())
    tier = [t for t in first["tiers"] if qty >= t["min_units"]][-1]
    cost = tier["unit_price"] * qty
    km = qty * 0.0025 * distance_km
    full = qty >= 1000
    return dict(
        sku=first["sku"],
        branches=list(allocations),
        allocations=allocations,
        total_units=qty,
        pallets=qty // 50,
        tier_applied=tier["tier"],
        unit_price_usd=tier["unit_price"],
        total_cost_usd=cost,
        cost_savings_usd=sum(p["total_cost_usd"] for p in plans) - cost,
        transport_mode="Truckload" if full else "LTL",
        upgraded_from_ltl=full,
        co2e_ltl_kg=km * 0.218,
        co2e_truckload_kg=km * 0.093,
        co2e_saved_kg=km * 0.125 if full else 0,
        primary_supplier=first["primary_supplier"],
    )


def consolidate_bulk_orders(sku=None, distance_km=250.0):
    return [combine(group, distance_km) for group in grouped_plans(sku) if len(group) > 1]


def find_rebalance_options(sku=None):
    metrics = [
        compute_advanced_inventory_metrics(sku=p, branch=b)
        for p, b in state()["items"]
        if sku is None or sku == p
    ]
    rows = []
    for to in metrics:
        gap = to["reorder_point"] - to["inventory_position"]
        if gap <= 0:
            continue
        for src in metrics:
            if src["sku"] != to["sku"]:
                continue
            surplus = src["on_hand"] - src["reorder_point"]
            qty = int(min(gap, surplus))
            if qty <= 0:
                continue
            a, b = src["branch"], to["branch"]
            km = distance(point(a), point(b))
            rows.append(
                dict(
                    from_branch=a,
                    to_branch=b,
                    sku=to["sku"],
                    item_name=state()["items"][to["sku"], b]["item_name"],
                    transfer_qty=qty,
                    donor_surplus_available=surplus,
                    distance_km=km,
                    estimated_cost_usd=km * 0.8,
                    co2e_kg=qty * 0.0025 * km * 0.093,
                    days_cover_gained=qty / max(0.1, to["avg_daily_demand"]),
                )
            )
    return rows


def execute_interbranch_transfer(from_branch, to_branch, sku, qty):
    if not any(
        o["from_branch"] == from_branch and o["to_branch"] == to_branch and 0 < qty <= o["transfer_qty"]
        for o in find_rebalance_options(sku=sku)
    ):
        raise ContractError("Transfer no longer available.")
    stock = state()["stock"]
    stock.update(
        {
            (sku, from_branch): stock.get((sku, from_branch), 0) - qty,
            (sku, to_branch): stock.get((sku, to_branch), 0) + qty,
        }
    )
    log(sku, "Transfer", source=from_branch, destination=to_branch, qty=qty)
    return dict(
        success=True,
        transfer_id=str(len(state()["audit"])),
        from_branch=from_branch,
        to_branch=to_branch,
        sku=sku,
        qty=qty,
        from_new_stock=compute_advanced_inventory_metrics(sku=sku, branch=from_branch)["on_hand"],
        to_new_stock=compute_advanced_inventory_metrics(sku=sku, branch=to_branch)["on_hand"],
    )


def get_bulk_orders(status=None):
    return [o for o in state()["orders"] if status is None or o["status"] == status]


def approve_bulk_order(po_id):
    for o in get_bulk_orders("PENDING_APPROVAL"):
        if o["po_id"] == po_id:
            o.update(status="DISPATCHED", shipment_id="SIM-" + po_id)
            state().setdefault("due", {})[po_id] = state()["tick"] + 24
            log(po_id, "Dispatched")
            return dict(
                success=True,
                po_id=po_id,
                status=o["status"],
                shipment_id=o["shipment_id"],
                message="Dispatched",
            )
    return dict(success=False, po_id=po_id, status=None, shipment_id=None, message="Order no longer pending")


def run_auto_sync_cycle(advance_trucks=True):
    s = state()
    before = len(s["audit"])
    delivered = 0
    s["tick"] += 1
    seed()
    s["items"] = {
        (r["sku"], r["branch"]): r for r in inventory.predict_inventory_shortages().to_dict("records")
    }
    usage = inventory.load_usage_history()
    s["usage"] = {
        k: g.sort_values("date").units_used.tolist()[-28:] for k, g in usage.groupby(["sku", "branch"])
    }
    for t in s["trucks"].values():
        if advance_trucks and t["status"] != "Delivered":
            advance(t, True)
            delivered += int(t["status"] == "Delivered")
    for o in get_bulk_orders("DISPATCHED"):
        if s["due"][o["po_id"]] <= s["tick"]:
            for site, n in o["allocations"].items():
                key = (o["sku"], site)
                s["stock"][key] = s["stock"].get(key, 0) + n
            o["status"] = "RECEIVED"
            delivered += 1
            log(o["po_id"], "Received")
    policy = get_replenishment_policy()
    created = []
    if policy["auto_replenish_enabled"]:
        waiting = {(o["sku"], b) for o in get_bulk_orders("PENDING_APPROVAL") for b in o["allocations"]}
        if policy["prefer_interbranch_rebalance"]:
            waiting.update((r["sku"], r["to_branch"]) for r in find_rebalance_options())
        for group in grouped_plans(pool=policy["consolidate_bulk_orders"]):
            eligible = [p for p in group if (p["sku"], p["branch"]) not in waiting]
            if not eligible:
                continue
            plan = combine(eligible, 250)
            pid = f"PO-{len(s['orders']) + 1:04}"
            order = {
                k: plan[k]
                for k in (
                    "sku",
                    "total_units",
                    "pallets",
                    "unit_price_usd",
                    "total_cost_usd",
                    "transport_mode",
                    "allocations",
                )
            }
            order.update(
                po_id=pid,
                status="PENDING_APPROVAL",
                triggered_by="(s, Q)",
                shipment_id=None,
                created_at=now(),
            )
            s["orders"].append(order)
            log(pid, "Created")
            if plan["total_cost_usd"] <= policy["auto_approve_limit_usd"]:
                approve_bulk_order(po_id=pid)
            created.append(order.copy())
    return dict(
        synced_at=now(),
        delta_events=len(s["audit"]) - before,
        deliveries_synced=delivered,
        alerts_triggered=len(detect_cargo_anomalies()),
        auto_pos_created=len(created),
        auto_pos=created,
        cloud_status="Session only",
    )


def emissions(mode, tonne_km, rfi):
    return tonne_km * MODES[mode] / 1000 * (1.9 if rfi and mode == "Air Freight" else 1)


def get_sdg_dashboard_metrics(include_aviation_rfi=False):
    s = state()
    split = {}
    for mode in MODES:
        km = sum(activity(t) for t in s["trucks"].values() if t["mode"] == mode)
        split[mode] = dict(tonne_km=km, co2e_kg=emissions(mode, km, include_aviation_rfi))
    volume = sum(r["tonne_km"] for r in split.values())
    for r in split.values():
        r["pct"] = 100 * r["tonne_km"] / volume if volume else 0
    total = sum(r["co2e_kg"] for r in split.values())
    items = [compute_advanced_inventory_metrics(sku=p, branch=b) for p, b in s["items"]]
    value = sum(m["on_hand"] * s["costs"][m["branch"], m["sku"]] for m in items)
    loss = sum(get_shipment_packages(sid)["loss_value_usd"] for sid in s["trucks"])
    over = sum(m["on_hand"] > 45 * m["avg_daily_demand"] for m in items)
    return dict(
        computed_at=now(),
        include_aviation_rfi=include_aviation_rfi,
        sdg_9={
            "9_4_1_kg_co2e_per_usd": total / max(1, value),
            "9_1_2_modal_split": split,
            "total_co2e_kg": total,
            "total_inventory_value_usd": value,
        },
        sdg_12={
            "12_2_overstock_ratio_pct": 100 * over / max(1, len(items)),
            "12_5_theft_and_shrinkage_flagged_usd": loss,
            "12_6_audit_events_logged": len(s["audit"]),
        },
        sdg_13={
            "13_1_total_co2e_kg": total,
            "13_1_annualized_co2e_kg": total * 365 / 30,
            "13_2_2_co2e_budget_utilization_pct": 100 * total / 5000,
            "13_1_lead_time_volatility_buffer_units": sum(m["safety_stock"] for m in items),
        },
    )


def optimize_pareto_modes(
    units, distance_km=200.0, w_cost=0.34, w_time=0.33, w_co2=0.33, include_aviation_rfi=False, preset=None
):
    weights = {"Eco-First": (0.1, 0.05, 0.85), "Balanced": (0.3, 0.5, 0.2), "Crisis": (0.05, 0.9, 0.05)}.get(
        preset, (w_cost, w_time, w_co2)
    )
    tonnes = units * 0.0025
    rows = []
    for mode, rate, speed, handling in [
        ("Rail (US diesel avg)", 0.04, 25, 48),
        ("Truckload Dry Van", 0.11, 65, 9),
        ("Air Freight", 0.72, 600, 2),
    ]:
        rows.append(
            dict(
                mode={"Air Freight": "Air Express", "Rail (US diesel avg)": "Rail"}.get(mode, mode),
                cost_usd=rate * tonnes * distance_km,
                lead_time_hours=handling + distance_km / speed,
                distance_km=distance_km,
                weight_tonnes=tonnes,
                co2e_kg=emissions(mode, tonnes * distance_km, include_aviation_rfi),
                normalized_score=0,
                is_winner=False,
            )
        )
    for key, norm, w in zip(
        ("cost_usd", "lead_time_hours", "co2e_kg"), ("norm_cost", "norm_time", "norm_co2"), weights
    ):
        values = [r[key] for r in rows]
        for r in rows:
            r[norm] = (r[key] - min(values)) / max(0.000001, max(values) - min(values))
            r["normalized_score"] += w * r[norm]
    rows.sort(key=lambda r: r["normalized_score"])
    rows[0]["is_winner"] = True
    return rows


def export_scope3_audit_bundle(fmt="csv", include_aviation_rfi=False):
    m = get_sdg_dashboard_metrics(include_aviation_rfi=include_aviation_rfi)
    content = json.dumps(m, indent=2)
    if fmt == "csv":
        content = pd.json_normalize(m).to_csv(index=False)
    return content, "session-scope3." + fmt


# Bind the verified API as a unit. Never mix session writes with live reads.
try:
    from backend import carbon, cloud_sync, packages, telemetry

    _exports = {
        db: ("verify_audit_chain", "reset_database"),
        cloud_sync: ("get_sync_health",),
        telemetry: (
            "run_auto_sync_cycle",
            "get_live_fleet_state",
            "get_truck_playback_history",
            "get_warehouse_geofences",
            "get_active_exceptions",
        ),
        packages: (
            "get_shipment_packages",
            "detect_cargo_anomalies",
            "export_forensic_incident_packet",
            "reconcile_delivered_packages",
        ),
        inventory: (
            "compute_advanced_inventory_metrics",
            "get_sawtooth_series",
            "flag_eta_anomalies",
            "get_replenishment_policy",
            "update_replenishment_policy",
            "calculate_bulk_order_plan",
            "consolidate_bulk_orders",
            "get_bulk_orders",
            "approve_bulk_order",
            "find_rebalance_options",
            "execute_interbranch_transfer",
        ),
        carbon: ("get_sdg_dashboard_metrics", "optimize_pareto_modes", "export_scope3_audit_bundle"),
    }
    _bindings = {name: getattr(module, name) for module, names in _exports.items() for name in names}
    _simulators = {
        label: getattr(telemetry if module == "telemetry" else packages, name)
        for label, (module, name, _) in INCIDENTS.items()
    }
except (ImportError, AttributeError):
    LIVE = False
else:
    globals().update(_bindings)
    LIVE = True


def sync_if_due():
    if st.session_state.get("paused") and "cycle" in st.session_state:
        return
    if time.monotonic() - st.session_state.get("last_tick", -10) >= 4.8:
        st.session_state.cycle = run_auto_sync_cycle(advance_trucks=True)
        st.session_state.last_tick = time.monotonic()
