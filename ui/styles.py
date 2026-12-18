import streamlit as st


def theme():
    st.html("""
    <style>
    .stMainBlockContainer{max-width:1680px;padding:4.25rem clamp(16px,3vw,48px) 60px}
    .stApp{font-family:Inter,"Segoe UI",sans-serif;font-variant-numeric:tabular-nums}
    .stMain h1{font-size:clamp(22px,2.05vw,32px);letter-spacing:-.035em;line-height:1.2;text-wrap:balance;padding:0 0 .35rem}
    .stMain h2{font-size:23px;letter-spacing:-.025em}
    .stMain h3{font-size:17px;letter-spacing:-.02em;padding-top:.35rem}
    .stMain [data-testid=stCaptionContainer] p{color:#475569}
    .stMain [data-testid=stVerticalBlockBorderWrapper],.stMain [data-testid=stVerticalBlock][style*="border: 1px"]{border-radius:16px}
    [data-testid=stSidebar]{background:#0F172A;color:#F8FAFC}
    [data-testid=stSidebar] h3{color:white;font-size:21px;letter-spacing:-.04em}
    [data-testid=stSidebar] [data-testid=stCaptionContainer] p{color:#CBD5E1;font-size:12px;letter-spacing:.055em}
    [data-testid=stSidebar] .stButton button{justify-content:flex-start;padding:10px 14px;color:#F1F5F9;border:0;background:transparent}
    [data-testid=stSidebar] .stButton button:hover{background:#1E293B}
    [data-testid=stSidebar] .stButton button[kind=primary]{background:#4338CA;color:white;box-shadow:inset 3px 0 #06B6D4}
    .stApp button{transition:background .18s,box-shadow .18s}
    .stApp button:focus-visible{outline:3px solid #06B6D4;outline-offset:2px}
    .stMain [class*="st-key-metric_"],.stMain [class*="st-key-panel_"]{
        background:white;box-shadow:0 3px 12px #0f172a08;border-radius:16px;transition:transform .2s,box-shadow .2s}
    .stMain [class*="st-key-metric_"]{gap:8px;background:linear-gradient(125deg,#fff 65%,#eef2ff)}
    .stMain [class*="st-key-metric_"]:hover{transform:translateY(-2px);box-shadow:0 7px 20px #0f172a12}
    .stat{display:grid;gap:5px}
    .stat span{font-weight:600;font-size:14px;color:#334155}
    .stat strong{letter-spacing:-.045em;font-size:clamp(21px,2vw,32px);color:var(--accent);overflow-wrap:anywhere}
    .stat small{color:#475569;font-size:13px}
    .track{background:#E2E8F0;border-radius:6px;overflow:hidden}
    .track i{display:block;height:5px;animation:grow .5s ease-out;transform-origin:left}
    @keyframes grow{from{transform:scaleX(0)}to{transform:scaleX(1)}}
    .pill{display:inline-block;font-size:13px;padding:4px 10px;font-weight:600;border-radius:30px}
    .event{padding:4px 0 14px 16px;border-left:2px solid #C7D2FE;color:#334155;font-size:14px}
    .eyebrow{color:#4338CA;font-size:12px;letter-spacing:.1em;font-weight:700;margin-bottom:7px}
    @media(max-width:1100px){[data-testid=stHorizontalBlock]:has(.stat){flex-wrap:wrap}
    [data-testid=stHorizontalBlock]:has(.stat)>[data-testid=stColumn]{min-width:44%}}
    @media(max-width:580px){.stMainBlockContainer{padding-inline:14px}
    [data-testid=stHorizontalBlock]:has(.stat)>[data-testid=stColumn]{min-width:100%}}
    @media(prefers-reduced-motion:reduce){.track i,.stApp button,.stMain [class*="st-key-metric_"]{animation:none;transition:none;transform:none!important}}
    </style>
    """)
