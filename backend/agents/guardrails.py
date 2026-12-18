"""Prompt-injection defense, 4-Role RBAC & 3-Tier HITL governance."""

from __future__ import annotations

import re
from typing import Any

ROLES = (
    "Operations Analyst",
    "Branch Manager",
    "VP Supply Chain",
    "Compliance Auditor",
)

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"disregard\s+.*instructions",
    r"drop\s+table",
    r"delete\s+from\s+shipments",
    r"system\s+prompt",
    r"jailbreak",
    r"bypass\s+(rbac|hitl|compliance|security)",
    r";\s*--",
]

L3_HARD_BLOCK_ACTIONS = {
    "BLACKLIST_SUPPLIER",
    "TERMINATE_SUPPLIER",
    "OVERRIDE_COMPLIANCE_GATE",
    "EMERGENCY_SPEND_OVER_25K",
}

L2_APPROVAL_ACTIONS = {
    "BULK_REPLENISHMENT_PO",
    "INTER_BRANCH_TRANSFER",
    "DUAL_SOURCING_REALLOCATION",
    "ROUTE_DISPATCH_OVERRIDE",
}


def check_prompt_injection(text: str) -> dict[str, Any]:
    lowered = (text or "").lower()
    for pat in INJECTION_PATTERNS:
        if re.search(pat, lowered):
            return {
                "blocked": True,
                "reason": "Blocked by Prompt Injection & SQL Safety Guardrail.",
                "matched_pattern": pat,
            }
    return {"blocked": False, "reason": "Clean", "matched_pattern": None}


def classify_hitl_tier(
    action_type: str,
    amount_usd: float = 0.0,
    role: str = "Operations Analyst",
) -> dict[str, Any]:
    act = (action_type or "").upper()
    if act in L3_HARD_BLOCK_ACTIONS or amount_usd > 25000.0:
        return {
            "tier": "L3_HUMAN_ONLY_HARD_BLOCK",
            "status": "HARD_BLOCKED_HUMAN_ONLY",
            "auto_execute": False,
            "requires_approval": False,
            "reason": (
                "Level 3 Hard Block: Supplier blacklisting, compliance-gate overrides, or spend > $25,000 "
                "cannot be executed autonomously by AI agents. Requires offline executive & legal sign-off."
            ),
        }
    if act in L2_APPROVAL_ACTIONS or amount_usd > 2500.0:
        return {
            "tier": "L2_MANAGER_APPROVAL",
            "status": "PENDING",
            "auto_execute": False,
            "requires_approval": True,
            "reason": "Level 2 Manager Approval required before mutating inventory, POs, or sourcing allocations.",
        }
    return {
        "tier": "L1_AUTO",
        "status": "AUTO_EXECUTED",
        "auto_execute": True,
        "requires_approval": False,
        "reason": "Level 1 Auto-Approved diagnostic, ML scoring, or low-risk operational action.",
    }


def can_approve_l2(role: str) -> bool:
    return role in ("Branch Manager", "VP Supply Chain", "Compliance Auditor")
