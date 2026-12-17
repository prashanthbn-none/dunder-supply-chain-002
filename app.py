"""Dunder Mifflin supply chain command center."""
import base64
import json
import math
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from html import escape

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components

from backend import db

st.set_page_config(page_title="Dunder Mifflin | Supply Chain", layout="wide")
NAVY, RED, AMBER, BLUE, GREEN = "#1E3A5F", "#B42318", "#B54708", "#175CD3", "#067647"
STATUS = {"Missing": RED, "Delayed": AMBER, "In Transit": BLUE, "Delivered": GREEN}
RISK = {"Critical": RED, "Warning": AMBER, "Healthy": GREEN}
# Dark inks for small text, pale surfaces for labels, stronger fills for data marks.
SURFACE = {NAVY: "#E9EFF7", RED: "#FEE4E2", AMBER: "#FEF0C7", BLUE: "#DBEAFE", GREEN: "#D1FADF"}
FILL = {NAVY: NAVY, RED: "#D92D20", AMBER: "#D97706", BLUE: "#2563EB", GREEN: "#028458"}
MARKERS = {status: FILL[ink] for status, ink in STATUS.items()}
state = st.session_state

st.html("""
<style>
.stMainBlockContainer{max-width:1560px;padding:3rem 3% 4rem}
[data-testid=stHeader]{background:transparent;height:2.8rem}
[data-testid=stSidebar]{border-right:1px solid #E4E7EC}
[data-testid=stSidebarUserContent]{padding:1.1rem}
[data-testid=stSidebar] button[kind=secondary]{justify-content:flex-start}
[data-testid=stSidebar] button p{font-size:14px}
[data-testid=stVerticalBlockBorderWrapper],.st-key-route,.st-key-mix,
.st-key-forecast,.st-key-order,.st-key-records,.st-key-log,.st-key-stock{background:white;border-radius:14px;box-shadow:0 2px 4px #10182804}
h1,h2,h3{letter-spacing:-.035em!important;color:#101828}
h1{font-size:1.65rem!important;padding:0!important}
h3{font-size:1.08rem!important;padding:0!important}
.stTabs [role=tablist]{overflow-x:auto}
.stTabs [role=tab]{height:44px;white-space:nowrap;color:#526078}
.stTabs [aria-selected=true] p{font-weight:650;color:#1E3A5F}
.stTabs [role=tabpanel]{padding-top:1rem}
.brand,.mast,.row,.label,.event{display:flex;align-items:center;gap:12px}
.brand{color:#1E3A5F;font-weight:850;letter-spacing:-.04em;font-size:19px}
.mast h1{margin:4px 0 0!important}
[data-testid=stSidebar] hr{margin:5px 0}
.stMain h3{margin-bottom:10px!important}
.kicker{font-size:11px;font-weight:700;color:#667085;text-transform:uppercase;letter-spacing:.11em}
.mast,.row,.label{justify-content:space-between}
.mast{flex-wrap:wrap;background:linear-gradient(105deg,#E6F8F2,#D9F1F4);color:#103F42;padding:20px 24px;border:1px solid #A9DCD4;
border-radius:14px;position:relative;overflow:hidden;isolation:isolate}
.mast h1{color:#103F42!important;font-size:clamp(21px,2vw,27px)!important;line-height:1.24}
.mast .kicker{color:#17665F}
.mast img{position:absolute;right:25%;height:100%;top:0;z-index:-1;opacity:.16}
.mast .online{background:#fff;color:#15584F;border:1px solid #ADDAD0;padding:7px 13px;box-shadow:0 2px 4px #12584B0A}
.mast .dot{color:#00855C;box-shadow:0 0 0 4px #DCF8EA;margin-right:10px}
.brand{padding:0 4px 8px}
[data-testid=stSidebar] summary p{font-weight:550}
[data-testid=stSidebar] .stButton button{background:#eaf1fb;border-color:#dbe6f4;color:#193c65}
[data-testid=stSidebar] .stButton button:hover{background:#dceafd;border-color:#acc5eb}
[data-testid=stSidebar] [data-testid=stExpander] details{border-color:#e4e7ec}
[data-testid=stSidebar] [data-testid=stExpander] summary{padding-block:12px}
[data-testid=stSidebar] .kicker{color:#425c7d}
.track{display:flex;align-items:center;gap:12px}
.track small{margin-left:auto;font-size:12px;font-weight:650;color:var(--ink);
background:var(--tint);border-radius:6px;padding:2px 7px;font-variant-numeric:tabular-nums}
.stTabs [aria-selected=true]{background:#e8f0fc;border-radius:8px 8px 0 0}
.stTabs [role=tab]{padding-inline:12px}
.stTabs [role=tablist]{gap:6px}
.stTabs [role=tab]:hover{background:#eff4fc}
.stMain [data-testid=stCaptionContainer] p{color:#526078}
.rail{height:4px;background:#eef2f7;border-radius:8px;overflow:hidden;margin-top:9px}
.rail div{height:100%;border-radius:8px}
.st-key-incidents,.st-key-delays{padding:10px 15px;border-radius:11px}
.st-key-incidents{background:#fff4f2;border:1px solid #fecdca;border-left:4px solid #d92d20}
.st-key-delays{background:#fffaeb;border:1px solid #fedf89;border-left:4px solid #d97706}
.st-key-delays button,.st-key-delays .issue{color:#93370d;border-color:#f3c065}
.st-key-incidents button{color:#912018;border-color:#f5b5ae}
.issue{font-size:14px;color:#912018;line-height:1.55;overflow-wrap:anywhere}
.issue b{margin-right:12px}
.itinerary{display:flex;flex-wrap:wrap;align-items:center;gap:18px;padding:16px 18px;
background:#f3f6fa;border-radius:10px;font-size:14px;margin-bottom:8px;overflow-wrap:anywhere}
.itinerary small{display:block;color:#526580;font-size:12px;margin-bottom:3px}
.itinerary .leg{flex:1;min-width:105px}
.itinerary .arrow{color:#74849b}
.panelhead{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
.panelhead b{letter-spacing:-.02em;font-size:17px}
.panelhead span{font-size:12px;color:#475467;background:#f2f4f7;padding:4px 9px;border-radius:7px}
@media(max-width:900px){.mast img,.itinerary .arrow{display:none}.mast{padding:15px}}
@media(prefers-reduced-motion:reduce){.kpi{transition:none!important}}
.online,.pill{font-size:12px;font-weight:600;padding:5px 10px;border-radius:20px;
background:#ecfdf3;color:#067647;white-space:nowrap}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:currentColor;margin-right:7px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(155px,100%),1fr));gap:12px}
.kpi{padding:13px 16px;background:#fff;border:1px solid #E4E7EC;border-radius:13px;
box-shadow:0 2px 4px #10182804;transition:box-shadow .15s}
.kpi:hover{box-shadow:0 4px 12px #1018280d}
.label,.row,.event{font-size:14px;color:#475467;font-weight:500}
.kpi strong{display:block;font-size:clamp(22px,2vw,30px);letter-spacing:-.04em;margin-top:6px;
font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.label span{display:grid;place-items:center;border-radius:8px;width:30px;height:30px;
background:var(--tint)}
.kpi strong{color:var(--ink)}
.kpi.summary{background:#1E3A5F;border-color:#1E3A5F}
.summary .label{color:#e4edfa}
.summary strong{color:white}
.kpi .label{font-weight:600}
.kpi .rail{background:var(--tint)}
.st-key-route,.st-key-mix,.st-key-forecast{border-color:#d9e2ee}
.st-key-records,.st-key-stock,.st-key-order{border-color:#dce4ee}
[data-testid=stSidebar] summary:hover{background:#f2f6fc}
.notice{border:1px solid #fecdca;border-left:4px solid #b42318;background:#fff6f5;
color:#912018;font-size:14px;padding:12px 16px;border-radius:10px;overflow-wrap:anywhere}
.warn{background:#fffaeb;border-color:#fedf89;border-left-color:#b54708;color:#93370d}
.row{padding:5px 3px}.row b{margin-left:auto;color:#101828}
.event{border-left:2px solid #E4E7EC;padding:0 0 18px 15px;align-items:flex-start}
.event small{color:#667085}.event div{overflow-wrap:anywhere}
@media(max-width:640px){.stMainBlockContainer{padding-inline:16px}.cards{grid-template-columns:1fr 1fr}
.kpi{padding:11px}.label{font-size:12px}.stTabs [role=tab]{padding-inline:5px}.event{flex-wrap:wrap}}
</style>
""")


def icon_url(body, size=24):
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}">{body}</svg>'
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def cards(items, total):
    paths = {
        "box": "M3 7l9-5 9 5v10l-9 5-9-5z M3 7l9 5 9-5M12 12v10M8 4l9 5",
        "alert": "M12 3L2 21h20z M12 10v4m0 3v.2",
        "clock": "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
        "truck": "M2 17V5h13v12H8m7-9h4l3 5v4h-2M6 15a2 2 0 1 0 .1 0M18 15a2 2 0 1 0 .1 0",
        "check": "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M8 12l3 3 5-6",
        "cost": "M2 5h20v14H2z M15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
    }
    html = ""
    for label, value, color, icon in items:
        icon = icon_url(f'<path d="{paths[icon]}" stroke="{color}" fill="none" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"/>')
        share = ""
        rail = ""
        if isinstance(value, int) and total and label != "Total shipments":
            pct = 100 * value / total
            share = f"<small>{pct:g}%</small>" if pct.is_integer() else f"<small>{pct:.1f}%</small>"
            rail = f'<div class="rail"><div style="width:{pct:.3f}%;background:{FILL[color]}"></div></div>'
        variant = "summary" if color == NAVY else ""
        html += f"""<div class="kpi {variant}" style="--ink:{color};--tint:{SURFACE[color]}"><div class="label">{label}<span style="color:{color}">
        <img src="{icon}" width="19" height="19" alt=""></span></div>
        <div class="track"><strong>{value}</strong>{share}</div>{rail}</div>"""
    st.html(f'<div class="cards">{html}</div>')


def notice(message, critical=True):
    st.html(f'<div role="status" class="notice {"" if critical else "warn"}">{escape(message)}</div>')


def table(df):
    if df.empty:
        st.caption("No records match this view.")
        return
    data = df.rename(columns=lambda name: name.replace("_", " ").capitalize())
    colors = STATUS | RISK

    def tint(value):
        color = colors.get(value, NAVY)
        return f"color:{color};background-color:{SURFACE[color]};font-weight:bold"

    for field in ("Status", "Risk level"):
        if field in data:
            data = data.style.map(tint, subset=[field])
            break
    st.dataframe(data, hide_index=True, width="stretch", column_config={
        "Id": "ID", "Sku": "SKU", "Shipment id": "Shipment ID",
        "Estimated cost": st.column_config.NumberColumn(format="dollar"),
        "Unit cost": st.column_config.NumberColumn(format="dollar"),
    })


def done(message, shipment=None):
    state.flash = message
    if shipment:
        state.focus_shipment = shipment
    st.rerun()


def sidebar(df):
    with st.sidebar:
        logo = icon_url("""
        <rect width="40" height="40" rx="10" fill="#1E3A5F"/>
        <path d="M7 24l13 6 13-6v4l-13 6-13-6z" fill="#91aed5"/>
        <path d="M7 17l13 6 13-6v4l-13 6-13-6z" fill="#c9dbf2"/>
        <path d="M6 13l14-7 14 7-14 7z" fill="white"/>""", 40)
        st.html(f"""<div class="brand"><img src="{logo}" width="40" height="40" alt="">
        <div>Dunder Mifflin<div class="kicker">Paper Company</div></div></div>""")
        st.divider()
        st.html('<div class="kicker">Shipment actions</div>')
        with st.expander("Update Shipment Status", icon=":material/edit_location_alt:"):
            sid = st.selectbox("Shipment ID", df.id.tolist())
            if sid:
                row = df[df.id == sid].iloc[0]
                st.caption(f"{row.status} · {row.current_location}")
                with st.form(f"update-{sid}", clear_on_submit=True):
                    status = st.selectbox("New status", list(STATUS), index=None, key=f"new-{sid}")
                    place = st.text_input("New location (optional)").strip()
                    if st.form_submit_button("Update Status", type="primary"):
                        if not status:
                            st.warning("Select a status.")
                        elif ship.update_shipment_status(sid, status, place or None):
                            done(f"{sid} updated to {status}.", sid)
                        else:
                            st.error("Shipment no longer available.")
        with st.expander("Dispatch New Shipment", icon=":material/local_shipping:"):
            with st.form("dispatch", clear_on_submit=True):
                supplier = st.text_input("Supplier").strip()
                origin = st.text_input("Origin").strip()
                destination = st.text_input("Destination").strip()
                due = st.date_input("Due date", date.today() + timedelta(days=7), min_value=date.today())
                if st.form_submit_button("Dispatch", type="primary"):
                    if all((supplier, origin, destination, due)):
                        sid = ship.add_shipment(supplier, origin, destination, due.isoformat())
                        done(f"Dispatched {sid} to {destination}.", sid)
                    else:
                        st.warning("Complete every dispatch field.")
        if st.button("Simulate Live Event", icon=":material/bolt:", width="stretch"):
            event = ship.simulate_live_event()
            done(event["message"], event["shipment_id"])
        st.divider()
        st.html('<div class="kicker">Inventory actions</div>')
        if st.button("Simulate Usage Day", icon=":material/calendar_today:", width="stretch"):
            result = inv.simulate_usage_day()
            done(f"Consumed {result['total_units_consumed']:,} units across {result['skus_updated']} stock records.")
        if st.button("Sync Delivered Shipments", icon=":material/sync:", width="stretch"):
            count = inv.sync_delivered_shipments()
            done(f"Inventory updated from {count} delivered shipment line(s)." if count else "Inventory is already up to date.")
        st.caption("Simulations change the demo database. Sync applies unreceived deliveries to stock.")
        st.divider()
        with st.expander("Reset Demo Database", icon=":material/restart_alt:"):
            st.warning("Reset replaces all shipments, stock and history with the demo seed data.")
            with st.form("reset"):
                confirm = st.text_input("Type RESET to confirm")
                if st.form_submit_button("Reset Demo Database"):
                    if confirm == "RESET":
                        db.reset_database()
                        state.clear()
                        done("Demo database restored.")
                    else:
                        st.error("Enter RESET to proceed.")
        st.caption("EXCEPTIONS 2026  ·  RVCE Bengaluru")


def carto(points):
    modern = hasattr(px, "scatter_map")
    scatter = px.scatter_map if modern else px.scatter_mapbox
    span = max(points.lat.max() - points.lat.min(), points.lon.max() - points.lon.min(), .05)
    fig = scatter(points, lat="lat", lon="lon", color="status", color_discrete_map=MARKERS,
                  center=dict(lat=(points.lat.max()+points.lat.min())/2,
                              lon=(points.lon.max()+points.lon.min())/2),
                  zoom=min(10, math.log2(105 / span)), custom_data=["details"],
                  **{"map_style" if modern else "mapbox_style": "carto-positron"})
    fig.update_traces(marker_size=16, marker_opacity=.95, hovertemplate="%{customdata[0]}<extra></extra>")
    fig.update_layout(height=330, showlegend=False, margin=dict(t=0, b=0, l=0, r=0))
    return fig


def shipment_map(df):
    if df.empty:
        st.info("No shipments to map.")
        return
    mapped = ship.get_shipment_map_data(df).dropna(subset=["lat", "lon"]).copy()
    if mapped.empty:
        st.info("No coordinates available for these shipments.")
        return
    # Never jitter coordinates. Group co-located shipments in priority order.
    mapped["priority"] = mapped.status.map({s: i for i, s in enumerate(STATUS)}).fillna(9)
    hubs = []
    for (lat, lon), group in mapped.sort_values("priority", kind="stable").groupby(["lat", "lon"]):
        lines = [f"{r['id']} · {r['status']} · {r['supplier']}\n"
                 f"{r['current_location']} → {r['to']} · Due {r['due_date']}"
                 for r in group.to_dict("records")]
        badges = [{"status": s, "color": MARKERS.get(s, NAVY), "count": int(n),
                   "text": "#101828" if s == "Delayed" else "#FFFFFF"}
                  for s, n in group.status.value_counts(sort=False).items()]
        hubs.append(dict(lat=float(lat), lon=float(lon), status=group.iloc[0].status,
                         badges=badges, title="\n\n".join(lines),
                         details="<br><br>".join(escape(s).replace("\n", "<br>") for s in lines)))
    fig = carto(pd.DataFrame(hubs))
    key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    if key:
        google_map(key, hubs, fig)
    else:
        st.plotly_chart(fig, theme=None, config={"displayModeBar": "hover"})
    st.caption("Simulated locations · No GPS feed. Shared hubs group shipments by priority. "
               "Hover or select a marker for details.")


def google_map(key, hubs, fig):
    """Embed a browser-restricted Maps key and a self-contained Plotly fallback."""
    from plotly.offline import get_plotlyjs

    map_id = os.getenv("GOOGLE_MAPS_MAP_ID", "").strip() or "DEMO_MAP_ID"
    # Escape script boundaries even in database values. Never interpolate into innerHTML.
    payload = json.dumps([key, map_id, hubs]).replace("<", "\\u003c")
    fallback = fig.to_json().replace("<", "\\u003c")
    page = """<!doctype html><html lang="en"><head>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
    body{margin:0;font:13px system-ui;color:#101828}
    #map{height:330px;background:#f8f9fb;overflow:hidden;border-radius:9px}
    .pin{display:flex;padding:3px;gap:2px;background:white;border-radius:18px;
         box-shadow:0 2px 7px #10182855;cursor:pointer}
    .pin span{min-width:24px;line-height:24px;border-radius:14px;color:white;
              text-align:center;font:600 13px/24px system-ui}
    .details{white-space:pre-line;font:13px/1.5 system-ui;overflow-wrap:anywhere;max-height:155px}
    #message{position:absolute;left:8px;top:8px;border-radius:6px;padding:6px 9px;
             background:#fff;box-shadow:0 1px 6px #10182821;pointer-events:none}
    #message:empty{display:none}
    </style></head><body>
    <div id="map" aria-label="Simulated shipment locations"></div>
    <div id="message" role="status">Loading Google Maps…</div>
    <script>""" + get_plotlyjs() + """</script><script>
    const [key,mapId,hubs] = """ + payload + """;
    const fig = """ + fallback + """;
    const el = document.getElementById('map');
    const message = document.getElementById('message');
    let failed = false;
    const timeout = setTimeout(useCarto, 10000);

    function useCarto(){
      if(failed) return;
      failed = true;
      clearTimeout(timeout);
      const panel = document.createElement('div');
      el.replaceWith(panel);
      message.textContent = 'Google Maps unavailable · Carto';
      Plotly.newPlot(panel, fig.data, fig.layout, {responsive:true, displaylogo:false});
    }

    window.gm_authFailure = useCarto;
    window.startMap = async () => {
      try {
        const {AdvancedMarkerElement} = await google.maps.importLibrary('marker');
        if(failed) return;
        const map = new google.maps.Map(el, {
          mapId, zoom:9, center:{lat:hubs[0].lat,lng:hubs[0].lon},
          fullscreenControl:true, mapTypeControl:true, zoomControl:true,
          streetViewControl:false, mapTypeControlOptions:{mapTypeIds:['roadmap','satellite']}
        });
        const bounds = new google.maps.LatLngBounds();
        const info = new google.maps.InfoWindow({maxWidth:320});
        for(const hub of hubs){
          const position = {lat:hub.lat,lng:hub.lon};
          bounds.extend(position);
          const marker = new AdvancedMarkerElement({map,position,title:hub.title,gmpClickable:true});
          const pin = document.createElement('div');
          pin.className = 'pin';
          for(const badge of hub.badges){
            const part = document.createElement('span');
            part.style.backgroundColor = badge.color;
            part.style.color = badge.text;
            part.textContent = badge.count;
            part.title = badge.status;
            pin.append(part);
          }
          marker.append(pin);
          marker.addListener('click', () => {
            const content = document.createElement('div');
            content.className = 'details';
            content.textContent = hub.title;
            info.setContent(content);
            info.open({anchor:marker,map});
          });
        }
        if(hubs.length > 1) map.fitBounds(bounds, 40);
        google.maps.event.addListenerOnce(map,'idle', () => {
          clearTimeout(timeout);
          if(!failed) message.textContent = '';
        });
      } catch(error) { useCarto(); }
    };
    const script = document.createElement('script');
    script.onerror = useCarto;
    script.src = 'https://maps.googleapis.com/maps/api/js?loading=async&v=weekly&callback=startMap&key='
                 + encodeURIComponent(key);
    document.head.append(script);
    </script></body></html>"""
    if hasattr(st, "iframe"):
        st.iframe(page, height=332, alt="Shipment map with simulated locations")
    else:
        components.html(page, height=332)


def distribution(df):
    counts = df.status.value_counts().reindex(list(dict.fromkeys([*STATUS, *df.status])), fill_value=0)
    colors = [MARKERS.get(s, NAVY) for s in counts.index]
    fig = go.Figure(go.Pie(labels=counts.index, values=counts.values, hole=.76, sort=False,
                           direction="clockwise", marker=dict(colors=colors, line=dict(color="white", width=3)),
                           textinfo="none", hovertemplate="%{label} · %{value} (%{percent})<extra></extra>"))
    fig.update_layout(height=184, showlegend=False, margin=dict(t=3, b=3, l=0, r=0),
                      annotations=[dict(text=f"<b>{len(df)}</b>", x=.5, y=.56, showarrow=False,
                                        font=dict(size=30, color=NAVY)),
                                   dict(text="Shipments", x=.5, y=.36, showarrow=False,
                                        font=dict(size=12, color="#667085"))])
    st.plotly_chart(fig, theme=None, config={"displayModeBar": False})
    rows = "".join(f'<div class="row"><div><i class="dot" style="color:{color}"></i>{escape(s)}</div>'
                   f'<b>{n}</b><span style="width:46px;text-align:right">{n/len(df):.0%}</span></div>'
                   for (s, n), color in zip(counts.items(), colors))
    st.html(f"<div>{rows}</div>")


def show_shipment(sid=None):
    state.update(query=sid or "", status="All", dest="All", history=sid or "All")


def itinerary(row):
    stops = [("Origin", row["from"]), ("Last reported", row.current_location),
             ("Destination", row.to), ("Due date", row.due_date)]
    legs = [f'<div class="leg"><small>{label}</small><b>{escape(str(value))}</b></div>'
            for label, value in stops]
    color = STATUS.get(row.status, NAVY)
    path = '<span class="arrow" aria-hidden="true">→</span>'.join(legs[:3])
    st.html(f"""<div class="itinerary"><div><small>{escape(row.id)}</small>
    <b style="color:{color}">{escape(row.status)}</b></div>{path}{legs[-1]}</div>""")


def panel_heading(title, detail):
    st.html(f'<div class="panelhead"><b role="heading" aria-level="3">{escape(title)}</b>'
            f'<span>{escape(detail)}</span></div>')


def tracker(df):
    stats = ship.get_shipment_kpis(df)
    cards([("Total shipments", stats["total"], NAVY, "box"), ("Missing", stats["missing"], RED, "alert"),
           ("Delayed", stats["delayed"], AMBER, "clock"),
           ("In transit", int((df.status == "In Transit").sum()), BLUE, "truck"),
           ("Delivered", int((df.status == "Delivered").sum()), GREEN, "check")], len(df))
    urgent = df[df.needs_attention]
    if not urgent.empty:
        urgent = urgent.sort_values("status", ascending=False, kind="stable")
        first = urgent.iloc[0]
        with st.container(key="incidents" if stats["missing"] else "delays"):
            info, action = st.columns([4, 1], vertical_alignment="center")
            info.html(f"""<div class="issue"><b>{len(urgent)} requiring attention</b>
            {escape(first.id)} · {escape(first.status)} · {escape(first["from"])} → {escape(first.to)}
            </div>""")
            with action.popover("Review", icon=":material/priority_high:", width="stretch"):
                st.caption("Select a shipment to see its route and timeline.")
                for row in urgent.itertuples():
                    st.button(f"{row.id} · {row.status} · {row.to}", key=f"review-{row.id}",
                              on_click=show_shipment, args=(row.id,), width="stretch")
    else:
        st.success("No missing or delayed shipments.")
    a, b, c, reset = st.columns([2, 1, 1, .6], vertical_alignment="bottom")
    reset.button("Clear", icon=":material/filter_alt_off:", on_click=show_shipment, width="stretch")
    query = a.text_input("Search shipments", placeholder="Shipment ID or supplier", icon=":material/search:", key="query").strip()
    status = b.selectbox("Status", ["All", *dict.fromkeys([*STATUS, *df.status])], key="status")
    dest = c.selectbox("Destination", ["All", *sorted(df.to.unique())], key="dest")
    view = ship.filter_shipments(df, status, dest)
    if query:
        view = view[view.id.str.contains(query, case=False, regex=False) |
                    view.supplier.str.contains(query, case=False, regex=False)]
    if view.empty:
        st.info("No matching shipments. Clear the search or broaden the filters.")
    else:
        if len(view) == 1:
            itinerary(view.iloc[0])
        left, right = st.columns([1.9, 1])
        with left.container(border=True, key="route"):
            panel_heading("Shipment map", f"{len(view)} of {len(df)} shipments")
            shipment_map(view)
        with right.container(border=True, key="mix"):
            panel_heading("Status distribution", "Filtered view")
            distribution(view)

        with st.container(border=True, key="records"):
            st.subheader(f"Shipment ledger  ·  {len(view)} of {len(df)}")
            table(view[["id", "status", "supplier", "from", "to", "current_location", "due_date", "last_updated"]])
    with st.container(border=True, key="log"):
        st.subheader("Shipment timeline")
        selected = st.selectbox("Shipment history", ["All", *df.id], key="history")
        if selected != "All" and (len(view) != 1 or view.iloc[0].id != selected):
            itinerary(df[df.id == selected].iloc[0])
        events = ship.get_shipment_history(None if selected == "All" else selected)
        if events.empty:
            st.caption("No events recorded yet.")
        else:
            with st.container(height=280, border=False):
                for row in events.itertuples():
                    color = STATUS.get(row.status, NAVY)
                    st.html(f"""<div class="event"><span class="pill" style="color:{color};background:{SURFACE[color]}">
                    {escape(row.status)}</span><div><b>{escape(row.shipment_id)}</b> · {escape(str(row.location))}
                    <br>{escape(str(row.note or ''))}<br><small>{escape(row.timestamp)}</small></div></div>""")


def projection(item, qty):
    data = inv.get_stock_projection(item.branch, item.sku, horizon_days=21)
    if data.empty:
        st.info("No forecast available for this item.")
        return
    fig = go.Figure()
    fig.add_scatter(x=data.date, y=data.projected_stock, name="On hand only",
                    line=dict(color=FILL[BLUE], width=3), hovertemplate="%{y:,.1f} units")
    recovery = data.projected_stock + (data.day >= 7) * qty
    fig.add_scatter(x=data.date, y=recovery, name="Hypothetical restock",
                    line=dict(color=FILL[GREEN], dash="dash", width=2.5), hovertemplate="%{y:,.1f} units")
    fig.add_hline(y=float(item.safety_stock), line_color=FILL[AMBER], line_dash="dot",
                  annotation_text=f"Safety stock · {item.safety_stock}", annotation_font_color=AMBER)
    if data.projected_stock.min() < 0:
        fig.add_hrect(y0=float(data.projected_stock.min()), y1=0, fillcolor="#FFF1F0",
                      line_width=0, layer="below")
    zero = data[data.projected_stock <= 0]
    if not zero.empty:
        first = zero.iloc[0]
        fig.add_scatter(x=[first.date], y=[first.projected_stock], mode="markers",
                        marker=dict(color=FILL[RED], size=12, line=dict(width=2, color="white")), name=f"Stockout · day {first.day}")
    fig.update_layout(height=310, hovermode="x unified", margin=dict(t=24, b=0, l=0, r=12),
                      plot_bgcolor="white", font=dict(color="#475467"),
                      legend=dict(orientation="h", y=-.17), xaxis=dict(tickformat="%d %b", nticks=7),
                      yaxis=dict(title="Units", gridcolor="#eef1f6", zerolinecolor="#667085", rangemode="tozero"))
    st.plotly_chart(fig, theme=None)
    if not zero.empty and first.day < 7:
        st.warning(f"On-hand stock runs out by day {first.day}. A new day-7 delivery leaves a gap "
                   "unless other stock arrives sooner.")
    st.caption(f"Baseline excludes arrivals. Scenario adds {qty:,} units on day 7, the restock due date, "
               "at unchanged usage. Negative units represent unmet demand. Risk ratings include reliable incoming stock.")


def inventory(df):
    forecast = inv.predict_inventory_shortages()
    if forecast.empty:
        st.info("No inventory records available.")
        return
    k = inv.get_inventory_kpis(forecast)
    recs = inv.get_restock_recommendations(forecast)
    forecast = forecast.sort_values(["days_until_stockout", "branch"])
    cards([("Critical SKUs", k["critical_count"], RED, "alert"),
           ("Warning SKUs", k["warning_count"], AMBER, "clock"),
           ("Healthy SKUs", k["healthy_count"], GREEN, "check"),
           ("Reorder units", f"{forecast.recommended_reorder_qty.sum():,}", BLUE, "box"),
           ("Est. reorder cost", f"${k['total_reorder_value']:,.2f}", NAVY, "cost")], len(forecast))
    first = forecast.iloc[0]
    st.write(f"{k['total_skus']} branch–SKU records across {forecast.branch.nunique()} branches. "
             f"Shortest projected cover is {first.days_until_stockout:g} days for {first.sku} in {first.branch}.")
    incidents = [f"{s['shipment_id']} {s['status'].lower()} · {r.branch} / {r.sku} · "
                 f"{s['quantity']:,} units at risk · {r.risk_level}"
                 for r in forecast.itertuples() for s in r.risky_shipments]
    if incidents:
        notice(incidents[0], "Critical" in incidents[0])
        if len(incidents) > 1:
            with st.expander(f"Other shipment incidents ({len(incidents)-1})"):
                for incident in incidents[1:]:
                    st.text(incident)
    with st.container(border=True, key="forecast"):
        st.subheader("Stock outlook  ·  21 days")
        a, b = st.columns([1, 2])
        branch = a.selectbox("Branch", forecast.branch.unique().tolist())
        items = inv.filter_inventory(forecast, branch=branch).set_index("sku", drop=False)
        sku = b.selectbox("SKU", items.index.tolist(), format_func=lambda s: f"{s} · {items.loc[s, 'item_name']}")
        item = items.loc[sku]
        chart, order = st.columns([2, 1])
        with order:
            st.subheader("Restock shipment")
            ink = RISK[item.risk_level]
            st.html(f"""<div class="label"><b class="pill" style="color:{ink};background:{SURFACE[ink]}">
                    {escape(item.risk_level)}</b>{item.stock_on_hand:,} on hand · {item.reliable_incoming:,} incoming</div>""")
            st.write(item.shortage_reason or f"{item.days_until_stockout:g} days of projected cover.")
            suggested = int(item.recommended_reorder_qty)
            qty = st.number_input("Reorder quantity", min_value=1, value=suggested or None,
                                  placeholder="Enter units", key=f"qty-{branch}-{sku}-{suggested}")
            suppliers = list(dict.fromkeys([item.primary_supplier, *forecast.primary_supplier, *df.supplier]))
            supplier = st.selectbox("Restock supplier", suppliers, key=f"supplier-{branch}-{sku}")
            st.caption(f"Recommended {suggested:,} units · Estimated cost \u0024{(qty or 0)*item.unit_cost:,.2f}")
            if st.button("Create Restock Shipment", type="primary", width="stretch", disabled=not qty):
                sid = inv.create_restock_shipment(branch, sku, qty, supplier)
                done(f"Created {sid} for {qty:,} units of {sku} in {branch}. Open Shipment Tracker to view it.", sid)
        with chart:
            st.caption(f"{item.burn_rate:g} units/day  ·  {item.lead_time_days} days lead time  ·  "
                       f"Projected shortage with incoming stock  {item.projected_shortage_date}")
            projection(item, qty or max(1, math.ceil(item.burn_rate * 7)))
        with st.expander(f"Adjust stock  ·  {branch} / {sku}"):
            with st.form(f"adjust-{branch}-{sku}", clear_on_submit=True):
                delta = st.number_input("Unit change (positive or negative)", value=0, step=1)
                reason = st.text_input("Reason").strip()
                if st.form_submit_button("Apply Adjustment"):
                    if not reason or not delta:
                        st.warning("Enter a nonzero change and a reason.")
                    elif inv.adjust_stock(branch, sku, delta, reason):
                        done(f"Adjusted {branch} / {sku} by {delta:+,} units. Audit record saved.")
                    else:
                        st.error("Check the SKU and ensure the new balance is nonnegative.")
    with st.container(border=True, key="order"):
        st.subheader("Restock priorities")
        if recs.empty:
            st.success("No critical or warning items require a reorder.")
        else:
            st.caption("Select a branch and SKU above to place an order. Critical items appear first.")
            table(recs.merge(forecast[["branch", "sku", "days_until_stockout"]], on=["branch", "sku"])
                  .sort_values(["risk_level", "days_until_stockout"]))
    with st.container(border=True, key="stock"):
        st.subheader("Inventory ledger")
        a, b, c = st.columns([2, 1, 1])
        q = a.text_input("Search inventory", placeholder="SKU, item or category", icon=":material/search:").strip()
        risk = b.selectbox("Risk level", ["All", *RISK])
        site = c.selectbox("Inventory branch", ["All", *sorted(forecast.branch.unique())])
        view = inv.filter_inventory(forecast, risk_level=risk, branch=site, search=re.escape(q.lower()))
        table(view.drop(columns="risky_shipments"))
        with st.expander("Stock adjustment audit log"):
            table(inv.get_stock_adjustments())


@st.fragment(run_every=2)
def live_header(snapshot, summary):
    """Poll during an active session. Only refresh the whole dashboard on changes."""
    try:
        current = db.get_database_summary()
        shipments = ship.load_shipments()
    except (sqlite3.Error, pd.errors.DatabaseError, OSError):
        st.warning("Live updates unavailable. Showing the last loaded records. Retrying in 2 seconds.")
        return
    if current != summary or not shipments.equals(snapshot):
        st.rerun(scope="app")

    # Isometric paper stacks behind the title, drawn locally for offline demos.
    artwork = icon_url("""
    <g fill="none" stroke="#087C73" stroke-width=".65">
    <path d="M0 68L62 37L124 68L62 99Z M0 60L62 29L124 60L62 91Z
    M0 52L62 21L124 52L62 83Z M0 44L62 13L124 44L62 75Z
    M0 36L62 5L124 36L62 67Z M0 28L62 -3L124 28L62 59Z
    M0 20L62 -11L124 20L62 51Z M0 12L62 -19L124 12L62 43Z"/>
    </g>""", 100)
    st.html(f"""<div class="mast"><img src="{artwork}" alt="">
    <div><div class="kicker">Dunder Mifflin &nbsp; / &nbsp; Operations &nbsp; · &nbsp; {date.today():%d %b %Y}</div>
    <h1>Supply Chain Command Center</h1></div>
    <div class="online" title="{summary['shipments']} shipments · {summary['inventory']} stock records">
    <i class="dot"></i>SQLite · Checked {datetime.now():%H:%M:%S} · Every 2s</div></div>""")


def main():
    summary = db.get_database_summary()
    df = ship.load_shipments()
    live_header(df, summary)
    sidebar(df)
    if "flash" in state:
        st.success(state.pop("flash"))
    focus = state.pop("focus_shipment", None)
    if focus in df.id.values:
        state.update(query="", status="All", dest="All", history=focus)
        df = df.sort_values("id", key=lambda s: s != focus, kind="stable")
    tracking, prediction = st.tabs([
        ":material/local_shipping:  Shipment Tracker",
        ":material/inventory_2:  Inventory Predictor",
    ])
    with tracking:
        tracker(df)
    with prediction:
        inventory(df)


try:
    from backend import inventory as inv, shipments as ship
    main()
except (sqlite3.Error, pd.errors.DatabaseError, OSError) as exc:
    st.error(f"Database operation failed. Refresh and check the latest records before retrying. {exc}")
