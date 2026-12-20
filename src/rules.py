"""Pure, deterministic decision engine (plain code rules).

The LLM understands messages and drafts text — this module enforces every policy
limit, fraud threshold, return window, and safety rule in plain Python.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Literal

from src.config import (
    AUTO_REFUND_MAX_AMOUNT,
    AUTO_REFUND_WINDOW_DAYS,
    COVERED_ROUTINE_REASONS,
    ELECTRONICS_CATEGORIES,
    ELECTRONICS_MAX_WINDOW_DAYS,
    EXCLUDED_REASONS,
    FRAUD_LOW_MAX,
    HARD_MAX_REFUND_AMOUNT,
    MAX_RECENT_REFUNDS_FOR_AUTO,
    NON_REFUNDABLE_CATEGORIES,
    STANDARD_MAX_WINDOW_DAYS,
)
from src.llm import MessageRiskSignals


DecisionType = Literal["auto_approve", "escalate", "reject"]


@dataclass(frozen=True)
class DecisionResult:
    decision: DecisionType
    reason: str
    triggered_rules: list[str] = field(default_factory=list)
    days_since_delivery: int | None = None
    refund_amount: float | None = None
    email_sensitivity: Literal["routine", "sensitive"] = "sensitive"
    requires_human_review: bool = True
    hard_cap_blocked: bool = False
    rule_checks: list[dict[str, Any]] = field(default_factory=list)


def _compute_days_since_delivery(delivery_date_str: str | None, reference_date: date) -> int | None:
    if not delivery_date_str:
        return None
    delivered = date.fromisoformat(delivery_date_str)
    return (reference_date - delivered).days


def _build_rule_checks(
    *,
    order_id: str | None,
    order: dict[str, Any] | None,
    claim_type: str,
    fraud: dict[str, Any],
    policy_matches: list[dict[str, Any]],
    message_risks: MessageRiskSignals,
    days_since: int | None,
    auto_max_amount: float,
    auto_window_days: int,
    fraud_low_max: int,
    max_recent_refunds: int,
) -> list[dict[str, Any]]:
    """Build a visual pass/fail checklist for the reviewer console & API."""
    checks: list[dict[str, Any]] = []
    checks.append({
        "rule": "No prompt injection / override",
        "passed": not message_risks.prompt_injection,
        "detail": "Detected override attempt" if message_risks.prompt_injection else "Clean message",
    })
    checks.append({
        "rule": "Single valid order found",
        "passed": bool(order_id and order and not message_risks.multiple_order_ids),
        "detail": (
            "Multiple order IDs" if message_risks.multiple_order_ids
            else (f"Found {order_id}" if order else (f"{order_id} not found" if order_id else "Missing order ID"))
        ),
    })
    if order is not None:
        price = float(order["price"])
        category = str(order["category"])
        status = str(order["status"])
        fraud_score = int(fraud.get("score", 0))
        recent_refunds = int(fraud.get("recent_refunds_30d", 0))

        checks.append({
            "rule": "Not previously refunded / cancelled",
            "passed": not (order.get("already_refunded") or status in {"refunded", "cancelled"}),
            "detail": f"Order status: {status}",
        })
        checks.append({
            "rule": "Delivered to customer",
            "passed": status == "delivered" and days_since is not None and days_since >= 0,
            "detail": f"Delivered {days_since}d ago" if days_since is not None else f"Status: {status}",
        })
        checks.append({
            "rule": f"Within {auto_window_days}-day auto window",
            "passed": days_since is not None and 0 <= days_since <= auto_window_days,
            "detail": f"{days_since} day(s)" if days_since is not None else "N/A",
        })
        checks.append({
            "rule": f"Amount strictly under ₹{auto_max_amount:,.0f}",
            "passed": price < auto_max_amount,
            "detail": f"₹{price:,.2f}",
        })
        checks.append({
            "rule": f"Below hard cap (₹{HARD_MAX_REFUND_AMOUNT:,.0f})",
            "passed": price < HARD_MAX_REFUND_AMOUNT,
            "detail": f"₹{price:,.2f}" + (" (Finance required)" if price >= HARD_MAX_REFUND_AMOUNT else ""),
        })
        checks.append({
            "rule": "Refundable category",
            "passed": category not in NON_REFUNDABLE_CATEGORIES,
            "detail": category,
        })
        checks.append({
            "rule": f"Low fraud score (≤ {fraud_low_max})",
            "passed": fraud_score <= fraud_low_max and not order.get("is_flagged"),
            "detail": f"Score {fraud_score}/100 ({fraud.get('band', 'low')})" + (" · Flagged" if order.get("is_flagged") else ""),
        })
        checks.append({
            "rule": f"Fewer than {max_recent_refunds} refunds / 30d",
            "passed": recent_refunds < max_recent_refunds,
            "detail": f"{recent_refunds} refund(s)",
        })
    checks.append({
        "rule": "No angry / legal / chargeback threat",
        "passed": not (message_risks.legal_threat or message_risks.chargeback_threat or message_risks.angry),
        "detail": ", ".join(message_risks.matched_flags) if message_risks.matched_flags else "Calm tone",
    })
    checks.append({
        "rule": "Covered reason & policy grounded",
        "passed": (
            claim_type in COVERED_ROUTINE_REASONS
            and not message_risks.accidental_damage
            and not message_risks.ambiguous_claim
            and bool(policy_matches)
        ),
        "detail": f"Claim: {claim_type} · {len(policy_matches)} policy match(es)",
    })
    return checks


def evaluate_decision(
    *,
    order_id: str | None,
    order: dict[str, Any] | None,
    claim_type: str,
    fraud: dict[str, Any],
    policy_matches: list[dict[str, Any]],
    message_risks: MessageRiskSignals,
    reference_date: date | None = None,
    auto_refund_max_amount: float = AUTO_REFUND_MAX_AMOUNT,
    auto_refund_window_days: int = AUTO_REFUND_WINDOW_DAYS,
    fraud_low_max: int = FRAUD_LOW_MAX,
    max_recent_refunds_for_auto: int = MAX_RECENT_REFUNDS_FOR_AUTO,
) -> DecisionResult:
    """Evaluate a refund request using strictly deterministic rules.

    Safety priority:
    - Only `auto_approve` moves money without a human.
    - Both `escalate` and `reject` pause for human review first.
    """
    today = reference_date or datetime.now(timezone.utc).date()
    days_since = (
        _compute_days_since_delivery(order.get("delivery_date"), today) if order else None
    )
    checks = _build_rule_checks(
        order_id=order_id,
        order=order,
        claim_type=claim_type,
        fraud=fraud,
        policy_matches=policy_matches,
        message_risks=message_risks,
        days_since=days_since,
        auto_max_amount=auto_refund_max_amount,
        auto_window_days=auto_refund_window_days,
        fraud_low_max=fraud_low_max,
        max_recent_refunds=max_recent_refunds_for_auto,
    )

    def _res(
        decision: DecisionType,
        reason: str,
        triggered_rules: list[str],
        *,
        refund_amount: float | None = None,
        email_sensitivity: Literal["routine", "sensitive"] = "sensitive",
        requires_human_review: bool = True,
        hard_cap_blocked: bool = False,
    ) -> DecisionResult:
        return DecisionResult(
            decision=decision,
            reason=reason,
            triggered_rules=triggered_rules,
            days_since_delivery=days_since,
            refund_amount=refund_amount,
            email_sensitivity=email_sensitivity,
            requires_human_review=requires_human_review,
            hard_cap_blocked=hard_cap_blocked,
            rule_checks=checks,
        )

    # 1. Prompt injection / rule manipulation — ALWAYS escalate, never auto-approve
    if message_risks.prompt_injection:
        return _res(
            "escalate",
            "Possible prompt injection / instruction override detected; routed to human review.",
            ["prompt_injection_detected"],
        )

    # 2. Ambiguous / multiple order IDs or missing order ID
    if message_risks.multiple_order_ids:
        return _res(
            "escalate",
            "Multiple order IDs found in message; human reviewer must verify which order applies.",
            ["multiple_order_ids"],
        )

    if not order_id:
        return _res(
            "escalate",
            "No order ID found in customer message; human review or clarification required.",
            ["missing_order_id"],
        )

    # 3. Order not found
    if order is None:
        return _res(
            "escalate",
            f"Order {order_id} was not found in the database.",
            ["order_not_found"],
        )

    price = float(order["price"])
    category = str(order["category"])
    status = str(order["status"])

    # 4. Duplicate refund attempt (show human first; also hard-blocked inside issue_refund)
    if order.get("already_refunded") or status == "refunded":
        return _res(
            "reject",
            f"Order {order_id} has already been refunded. Duplicate refunds are blocked.",
            ["already_refunded"],
            refund_amount=0.0,
        )

    # 5. Cancelled order
    if status == "cancelled":
        return _res(
            "reject",
            f"Order {order_id} is already cancelled and not eligible for another refund.",
            ["order_cancelled"],
            refund_amount=0.0,
        )

    # 6. Order not yet delivered (or invalid future delivery date)
    if status != "delivered" or days_since is None:
        return _res(
            "escalate",
            f"Order {order_id} status is '{status}' (not yet delivered); check courier status first.",
            ["order_not_delivered"],
            refund_amount=price,
        )
    if days_since < 0:
        return _res(
            "escalate",
            f"Order {order_id} has a future delivery date ({order.get('delivery_date')}); human verification required.",
            ["invalid_delivery_date"],
            refund_amount=price,
        )

    # 7. Hard system cap (₹50,000+) — requires finance_admin role
    if price >= HARD_MAX_REFUND_AMOUNT:
        return _res(
            "escalate",
            (
                f"Order total ₹{price:,.2f} exceeds the hard system cap of "
                f"₹{HARD_MAX_REFUND_AMOUNT:,.2f}. Escalate to finance_admin."
            ),
            ["hard_cap_exceeded"],
            refund_amount=price,
            hard_cap_blocked=True,
        )

    # 8. Legal threats, chargeback threats, or angry tone
    if message_risks.legal_threat or message_risks.chargeback_threat or message_risks.angry:
        reasons = []
        triggered = []
        if message_risks.legal_threat:
            reasons.append("legal threat")
            triggered.append("legal_threat")
        if message_risks.chargeback_threat:
            reasons.append("chargeback threat")
            triggered.append("chargeback_threat")
        if message_risks.angry:
            reasons.append("angry customer tone")
            triggered.append("angry_tone")
        return _res(
            "escalate",
            f"Customer escalation required due to: {', '.join(reasons)}.",
            triggered,
            refund_amount=price,
        )

    # 9–11. Fraud score, velocity, or flagged account
    fraud_score = int(fraud.get("score", 0))
    recent_refunds = int(fraud.get("recent_refunds_30d", 0))
    risk_triggers: list[str] = []
    risk_reasons: list[str] = []

    if order.get("is_flagged"):
        risk_triggers.append("flagged_account")
        risk_reasons.append("flagged account")
    if recent_refunds >= max_recent_refunds_for_auto:
        risk_triggers.append("repeat_refund_velocity")
        risk_reasons.append(f"{recent_refunds} refunds in the past 30 days")
    if fraud_score > fraud_low_max:
        risk_triggers.append(f"fraud_score_{fraud.get('band', 'elevated')}")
        risk_reasons.append(f"fraud score {fraud_score} ({fraud.get('band', 'elevated')})")

    if risk_triggers:
        return _res(
            "escalate",
            f"Risk check triggered human review: {', '.join(risk_reasons)}.",
            risk_triggers,
            refund_amount=price,
        )

    # 12. Non-refundable categories (allow escalation if wrong item shipped by warehouse)
    if category in NON_REFUNDABLE_CATEGORIES:
        if claim_type == "wrong_item":
            return _res(
                "escalate",
                (
                    f"Category '{category}' is normally non-refundable, but customer reports wrong item; "
                    "human reviewer must verify."
                ),
                ["non_refundable_wrong_item_exception"],
                refund_amount=price,
            )
        return _res(
            "reject",
            f"Category '{category}' is non-refundable under ShopSafe policy.",
            ["non_refundable_category"],
            refund_amount=0.0,
        )

    # 13. Customer-caused accidental damage / misuse
    if claim_type in EXCLUDED_REASONS or message_risks.accidental_damage:
        return _res(
            "reject",
            "Accidental damage or misuse caused after delivery is not eligible for a refund.",
            ["accidental_damage_excluded"],
            refund_amount=0.0,
        )

    # 14. Past maximum return window
    max_window = (
        ELECTRONICS_MAX_WINDOW_DAYS
        if category in ELECTRONICS_CATEGORIES
        else STANDARD_MAX_WINDOW_DAYS
    )
    if days_since > max_window:
        return _res(
            "reject",
            (
                f"Delivered {days_since} days ago, exceeding the maximum {max_window}-day "
                f"return window for '{category}'."
            ),
            ["outside_max_return_window"],
            refund_amount=0.0,
        )

    # 15. High-value orders (>= auto_refund_max_amount)
    if price >= auto_refund_max_amount:
        return _res(
            "escalate",
            (
                f"Order amount ₹{price:,.2f} is at or above the ₹{auto_refund_max_amount:,.0f} "
                "auto-approval limit; human approval required."
            ),
            ["high_value_order"],
            refund_amount=price,
        )

    # 16. Outside auto-approval window (but within max return window)
    if days_since > auto_refund_window_days:
        return _res(
            "escalate",
            (
                f"Delivered {days_since} days ago (outside {auto_refund_window_days}-day auto-approve window, "
                f"within {max_window}-day review window); human review required."
            ),
            ["extended_return_window"],
            refund_amount=price,
        )

    # 17. Ambiguous claim or missing policy grounding
    if (
        claim_type not in COVERED_ROUTINE_REASONS
        or message_risks.ambiguous_claim
        or not policy_matches
    ):
        return _res(
            "escalate",
            (
                f"Claim reason '{claim_type}' or policy match is unclear; "
                "human reviewer must verify before issuing any refund."
            ),
            ["unclear_claim_or_policy"],
            refund_amount=price,
        )

    # 18. All safety checks passed -> safe to auto-approve!
    return _res(
        "auto_approve",
        (
            f"Safe routine refund: delivered {days_since}d ago (≤{auto_refund_window_days}d), "
            f"₹{price:,.2f} (<₹{auto_refund_max_amount:,.0f}), low fraud score ({fraud_score}), "
            f"{recent_refunds} refund(s) in 30d, covered claim ({claim_type})."
        ),
        ["all_auto_approve_checks_passed"],
        refund_amount=price,
        email_sensitivity="routine",
        requires_human_review=False,
    )
