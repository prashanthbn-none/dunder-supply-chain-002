"""Operational map of reported shipment positions and branch inventory risk."""

import base64
import math

import pydeck as pdk
import streamlit as st

import ui_components as ui
from backend import packages, telemetry


def truck(color):
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 44 44" width="88" height="88">
    <circle cx="22" cy="22" r="20" fill="{color}" stroke="white" stroke-width="3"/>
    <path fill="white" d="M8 14h17v13H8zM27 18h5l5 6v3H27z"/>
    <path fill="{color}" d="M29 20h2l3 4h-5z"/>
    <g fill="white" stroke="{color}" stroke-width="1.5"><circle cx="15" cy="28" r="3.5"/>
    <circle cx="31" cy="28" r="3.5"/></g></svg>"""
    return {
        "url": "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode(),
        "width": 88,
        "height": 88,
        "anchorY": 44,
    }


def rgb(color):
    return list(bytes.fromhex(color[1:]))


def severity(t):
    if t["theft_flag"] or t["door_seal_status"] == "BREACHED":
        return ui.RED
    if t["detour_flag"] or t["stalled_flag"] or t["highway_dwell_flag"]:
        return ui.AMBER
    return ui.BLUE


def dashes(path):
    # Split in geographic space so dashes work without deck.gl JS extensions.
    for a, b in zip(path, path[1:]):
        count = max(1, math.ceil(math.dist(a, b) * 8))
        for i in range(count):
            yield {"path": [[x + (y - x) * f / count for x, y in zip(a, b)] for f in (i, i + 0.55)]}


def draw_map(fleet, selected, history):
    visible = st.pills(
        "Map layers",
        ["Geofences", "Planned", "Actual"],
        selection_mode="multi",
        default=["Geofences", "Planned", "Actual"],
        key="fleet_layers",
    )
    pins, routes, trails, hubs = [], [], [], []
    for t in fleet:
        sid = t["shipment_id"]
        replay = history if sid == selected else []
        if not replay and (t["status"] == "Delivered" or None in (t["lat"], t["lon"])):
            continue
        point = replay[-1] if replay else t
        color = severity(t)
        pins.append(
            dict(
                sid=sid,
                position=[point["lon"], point["lat"]],
                icon=truck(color),
                angle=90 - float(point["heading_deg"]),
                summary=(
                    f"{sid} · {t['truck_id']} · {t['driver_name']}\n{t['status']} · {point['speed_kmh']} km/h"
                    f"\nSeal {point['door_seal_status']} · {t['packages_verified']}/{t['packages_expected']} verified"
                ),
            )
        )
        if "Planned" in visible:
            routes.extend(dashes(t["planned_path"]))
        path = [[r["lon"], r["lat"]] for r in replay] if replay else t["actual_path"]
        if len(path) > 1 and "Actual" in visible:
            trails.append(dict(path=path, color=rgb(color)))
    for hub in telemetry.get_warehouse_geofences():
        risk = hub["risk_level"]
        color = rgb(ui.STATUS.get(risk.title(), ui.GREEN))
        hubs.append(
            dict(
                position=[hub["lon"], hub["lat"]],
                branch=hub["branch"],
                color=color,
                fill=color + [38],
                radius=hub["radius_m"],
                summary=f"{hub['branch']} · {risk}",
            )
        )
    groups = {}
    for pin in pins:
        groups.setdefault(tuple(pin["position"]), []).append(pin)
    for group in groups.values():
        for i, pin in enumerate(group):
            pin["offset"] = [34 * (i - (len(group) - 1) / 2), 0]
    layers = []
    if routes:
        layers.append(
            pdk.Layer(
                "PathLayer",
                routes,
                id="routes",
                get_path="path",
                get_color=[100, 116, 139, 145],
                width_min_pixels=2,
            )
        )
    if trails:
        layers.append(
            pdk.Layer(
                "PathLayer", trails, id="trails", get_path="path", get_color="color", width_min_pixels=4
            )
        )
    if hubs and "Geofences" in visible:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                hubs,
                id="branches",
                get_position="position",
                get_radius="radius",
                get_fill_color="fill",
                get_line_color="color",
                stroked=True,
                radius_units="meters",
                line_width_min_pixels=2,
                pickable=True,
            )
        )
        layers.append(
            pdk.Layer(
                "TextLayer",
                hubs,
                id="warehouse-labels",
                get_position="position",
                get_text="branch",
                get_size=13,
                get_color=[15, 23, 42],
                get_pixel_offset=[0, 30],
                background=True,
                get_background_color=[255, 255, 255, 220],
            )
        )
    if history:
        point = history[-1]
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                [dict(pos=[point["lon"], point["lat"]])],
                id="playback",
                get_position="pos",
                get_radius=27,
                radius_units="pixels",
                get_fill_color=[29, 78, 216, 50],
                stroked=True,
                get_line_color=[29, 78, 216],
                line_width_min_pixels=2,
            )
        )
    layers.append(
        pdk.Layer(
            "IconLayer",
            pins,
            id="trucks",
            get_icon="icon",
            get_position="position",
            get_pixel_offset="offset",
            get_angle="angle",
            get_size=40,
            pickable=True,
            auto_highlight=True,
        )
    )
    deck = pdk.Deck(
        layers=layers,
        map_provider="carto",
        map_style="https://basemaps.cartocdn.com/gl/positron-gl-style/style.json",
        initial_view_state=pdk.ViewState(latitude=41.9, longitude=-74.2, zoom=5.4),
        tooltip={
            "text": "{summary}",
            "style": {
                "backgroundColor": "#0F172A",
                "color": "white",
                "fontSize": "13px",
                "whiteSpace": "pre-line",
                "borderRadius": "8px",
            },
        },
    )
    event = st.pydeck_chart(
        deck, height=490, width="stretch", key="fleet_deck", on_select="rerun", selection_mode="single-object"
    )
    chosen = event.get("selection", {}).get("objects", {}).get("trucks", [])
    sid = chosen[0].get("sid") if chosen else None
    if sid and sid != st.session_state.get("last_pin"):
        ui.focus(sid)
    st.session_state.last_pin = sid
    st.caption("Cobalt · on route   /   Amber · detour or stall   /   Crimson · theft or seal breach")


def exceptions(rows, ids):
    ui.title(f"Impact-ranked exceptions · {len(rows)}")
    if not rows:
        st.success("No open exceptions.")
        return
    with st.container(height=290, width="stretch", border=False):
        for i, r in enumerate(rows):
            entity = r["entity_id"]
            color = ui.RED if r["severity"].lower() in ("critical", "high") else ui.AMBER
            st.html(ui.badge(r["severity"], color) + ui.badge(f"${r['impact_score_usd']:,.2f}", ui.BLUE))
            st.text(f"{entity} · {r['title']}")
            st.caption(r["detail"])
            if r["days_cover_impact"] is not None:
                st.caption(f"{r['days_cover_impact']:.1f} days of cover at risk")
            if entity in ids:
                st.button(
                    "Focus " + entity,
                    key=f"alert_{i}_{entity}",
                    on_click=ui.focus,
                    args=(entity,),
                    type="tertiary",
                    width="content",
                )
            elif r["category"] == "STOCKOUT_RISK" and ":" in entity:
                if st.button("Inspect stock", key=f"stock_{i}", type="tertiary", width="content"):
                    st.session_state.stock_target = entity.split(":", 1)
                    st.switch_page(ui.INVENTORY)
            st.divider()


@st.fragment(run_every="5s")
def fleet():
    ui.render_top_utility_bar()
    st.toggle(
        "Live telemetry · 5s",
        key="auto_sync_enabled",
        on_change=ui.remember,
        args=("auto_sync_enabled",),
    )
    rows = telemetry.get_live_fleet_state()
    alerts = sorted(telemetry.get_active_exceptions(), key=lambda r: r["impact_score_usd"], reverse=True)
    ids = [r["shipment_id"] for r in rows]
    # Custody counts loaded and in-transit boxes as verified, unlike raw telemetry.
    for row in rows:
        manifest = packages.get_shipment_packages(shipment_id=row["shipment_id"])
        row.update(packages_verified=manifest["verified_count"], packages_expected=manifest["expected_count"],
                   packages_missing=manifest["missing_count"])
    expected = sum(r["packages_expected"] for r in rows)
    verified = sum(r["packages_verified"] for r in rows)
    selected_truck = next((r for r in rows if r["shipment_id"] == st.session_state.selected_shipment_id),
                          rows[0] if rows else None)
    package_note = "No active shipments"
    if selected_truck:
        package_note = (f"{selected_truck['shipment_id']} · {selected_truck['packages_verified']}/"
                        f"{selected_truck['packages_expected']} verified · {selected_truck['packages_missing']} missing")
    speed = sum(t["speed_kmh"] for t in rows) / len(rows) if rows else None
    impact = sum(r["impact_score_usd"] for r in alerts)
    ui.metrics(
        [
            ("Active trucks", len(rows), "Undelivered trips", ui.BLUE),
            ("Active exceptions", len(alerts), f"${impact:,.2f} at risk", ui.RED),
            (
                "Avg fleet speed",
                f"{speed:.1f} km/h" if speed is not None else "—",
                f"{sum(bool(r['stalled_flag']) for r in rows)} stalled",
                ui.AMBER,
            ),
            ("Verified packages", f"{verified:,} / {expected:,}", package_note, ui.GREEN),
        ]
    )
    left, right = st.columns([7, 3], gap="medium")
    with left, ui.card("map", True):
        ui.title("Live fleet map")
        canvas = st.container(width="stretch")
        replay = []
        selected = None
        if ids:
            a, b = st.columns([2, 3], vertical_alignment="bottom")
            with a:
                selected = ui.choose_shipment(ids, "playback_choice")
            history = telemetry.get_truck_playback_history(shipment_id=selected)
            with b:
                play = st.toggle("Route playback", key="play_" + selected, disabled=not history)
                if play and history:
                    n = (
                        st.slider("Telemetry ping", 1, len(history), key="ping_" + selected)
                        if len(history) > 1
                        else 1
                    )
                    replay = history[:n]
            if replay:
                p = replay[-1]
                st.text(
                    f"{p['recorded_at']} · {p['lat']:.5f}, {p['lon']:.5f} · {p['speed_kmh']} km/h · "
                    f"{p['cross_track_km']:.1f} km off route · Dwell {p['dwell_minutes']} min · "
                    f"Seal {p['door_seal_status']} · GPS {'online' if p['gps_signal_ok'] else 'lost'}"
                )
        with canvas:
            draw_map(rows, selected, replay)
    with right, ui.card("inspector", True):
        exceptions(alerts, ids)
        if not ids:
            st.info("No active trucks.")
            return
        ui.title("Truck & cargo")
        sid = ui.choose_shipment(ids, "fleet_choice")
        t = rows[ids.index(sid)]
        st.html(ui.badge(t["status"], severity(t)) + ui.esg(t["co2e_kg"]))
        st.text(f"{t['truck_id']} · {t['driver_name']}")
        if t["stalled_flag"]:
            st.html(ui.badge("STALLED", ui.RED))
        ui.mini(
            [
                ("Live speed", f"{t['speed_kmh']} km/h"),
                ("Dynamic ETA", ui.eta(t)),
                ("Off route", f"{t['cross_track_km']:.2f} km"),
                ("Dwell / detention", f"{t['dwell_minutes']} min"),
            ]
        )
        ui.readings(
            [("Door seal", t["door_seal_status"]), ("GPS signal", "Online" if t["gps_signal_ok"] else "Lost")]
        )
        st.progress(
            ui.pct(t["packages_verified"] / max(1, t["packages_expected"])),
            text=f"{t['packages_verified']} / {t['packages_expected']} verified · {t['packages_missing']}/{t['packages_expected']} missing",
        )
        if st.button("View custody", type="primary", width="stretch"):
            ui.open_orders(sid)


fleet()
