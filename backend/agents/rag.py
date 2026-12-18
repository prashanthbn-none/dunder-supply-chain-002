"""Deterministic 384-dim SOP RAG with live Supabase pgvector sync + offline cosine fallback."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

EMBED_DIM = 384

SOPS: list[dict[str, str]] = [
    {
        "sop_id": "SOP-001",
        "title": "Cargo Theft & Seal Breach Forensics Protocol",
        "category": "Forensics",
        "content": (
            "When shipment package scans detect missing cartons or broken tamper seals (such as SHP-101 "
            "7/10 intact vs 3/10 missing worth $825), immediately quarantine custody records, generate a "
            "SHA-256 forensic packet, freeze carrier payout, and escalate to Compliance Auditor."
        ),
    },
    {
        "sop_id": "SOP-002",
        "title": "CP3 Supplier Compliance Gate & Blacklist Protocol",
        "category": "Procurement",
        "content": (
            "Any supplier triggering a Critical Compliance Gate breach (such as Prince Family Paper on SHP-101) "
            "is automatically marked RESTRICTED and excluded from automated replenishment and route allocation. "
            "Permanent blacklisting or contract termination is a Level 3 Human-Only action requiring VP Supply Chain sign-off."
        ),
    },
    {
        "sop_id": "SOP-003",
        "title": "Bulk (s, Q) Replenishment & Spend-Cap Authority",
        "category": "Inventory",
        "content": (
            "Reorder triggers follow continuous-review (s, Q) policy using reliability-adjusted safety stock. "
            "Orders under $2,500 execute at L1 Auto; bulk orders between $2,500 and $25,000 require L2 Manager Approval; "
            "emergency spend exceeding $25,000 is L3 Human-Only."
        ),
    },
    {
        "sop_id": "SOP-004",
        "title": "CP4 Smart Warehouse RFID Sensor Escalation & Rebalancing",
        "category": "Warehouse",
        "content": (
            "Automated RFID dock and shelf sensors continuously monitor stock utilization and days of supply "
            "across Scranton, Utica, Albany, Stamford, and Nashua. Breaches trigger automated restock queues "
            "or surplus rebalancing exclusively through TRUSTED suppliers."
        ),
    },
    {
        "sop_id": "SOP-005",
        "title": "Multi-Stop Route Optimization & UN SDG 9/12/13 Carbon Policy",
        "category": "Sustainability",
        "content": (
            "Consolidate point-to-point LTL dispatches into 2-opt multi-stop truckload routes to cut cost and "
            "Scope 3 CO2e emissions aligned with UN SDGs 9 (Industry Innovation), 12 (Responsible Consumption), "
            "and 13 (Climate Action). Avoid active detour and theft corridors automatically."
        ),
    },
    {
        "sop_id": "SOP-006",
        "title": "ML Anomaly Detection & GPS Spoofing Escalation",
        "category": "DataScience",
        "content": (
            "Isolation Forest telemetry anomaly scores above 70/100 or Random Forest supplier delay risk above 60% "
            "must trigger proactive route rerouting, carrier verification, and dual-sourcing contingency buffers."
        ),
    },
]


def _load_env() -> dict[str, str]:
    env = dict(os.environ)
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def _supabase_headers(key: str) -> dict[str, str]:
    headers = {
        "apikey": key,
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def embed_text(text: str, dim: int = EMBED_DIM) -> list[float]:
    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    if not tokens:
        return vec
    # Unigrams + bigrams for sharper semantic matching
    grams = tokens + [f"{tokens[i]}_{tokens[i+1]}" for i in range(len(tokens) - 1)]
    for g in grams:
        digest = hashlib.sha256(g.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def sync_sops_to_supabase() -> dict[str, Any]:
    env = _load_env()
    url = env.get("SUPABASE_URL", "").rstrip("/")
    key = env.get("SUPABASE_SECRET_KEY") or env.get("SUPABASE_SERVICE_ROLE_KEY") or env.get("SUPABASE_KEY") or ""
    if not url or not key:
        return {"synced": False, "count": 0, "mode": "offline_fallback", "reason": "Supabase env not configured"}

    payload = [
        {
            "sop_id": s["sop_id"],
            "title": s["title"],
            "category": s["category"],
            "content": s["content"],
            "embedding": embed_text(f"{s['sop_id']} {s['title']} {s['category']} {s['content']}"),
        }
        for s in SOPS
    ]
    req = urllib.request.Request(
        f"{url}/rest/v1/sop_embeddings?on_conflict=sop_id",
        data=json.dumps(payload).encode("utf-8"),
        headers=_supabase_headers(key),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            return {"synced": resp.status in (200, 201, 204), "count": len(payload), "mode": "supabase_pgvector"}
    except Exception as exc:
        return {"synced": False, "count": 0, "mode": "offline_fallback", "reason": str(exc)[:140]}


def retrieve_sops(query: str, top_k: int = 3) -> list[dict[str, Any]]:
    q_vec = embed_text(query)
    env = _load_env()
    url = env.get("SUPABASE_URL", "").rstrip("/")
    key = env.get("SUPABASE_SECRET_KEY") or env.get("SUPABASE_SERVICE_ROLE_KEY") or env.get("SUPABASE_KEY") or ""

    if url and key:
        rpc_body = {"query_embedding": q_vec, "match_count": top_k}
        headers = _supabase_headers(key)
        headers.pop("Prefer", None)
        req = urllib.request.Request(
            f"{url}/rest/v1/rpc/match_sops",
            data=json.dumps(rpc_body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
                if isinstance(rows, list) and rows:
                    return [
                        {
                            "sop_id": r.get("sop_id", "SOP"),
                            "title": r.get("title", ""),
                            "category": r.get("category", "Policy"),
                            "content": r.get("content", ""),
                            "similarity": round(float(r.get("similarity", 0.5)), 3),
                            "source": "supabase_pgvector",
                        }
                        for r in rows[:top_k]
                    ]
        except Exception:
            pass

    scored = []
    for s in SOPS:
        s_vec = embed_text(f"{s['sop_id']} {s['title']} {s['category']} {s['content']}")
        sim = _cosine(q_vec, s_vec)
        scored.append({**s, "similarity": round(float(sim), 3), "source": "local_cosine_fallback"})
    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[:top_k]
