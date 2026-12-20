"""Plain Python tools with strict permission levels.

Permission matrix:
- lookup_order   [READ]          Runs freely
- search_policy  [READ]          Runs freely
- check_fraud    [READ]          Runs freely
- issue_refund   [WRITE MONEY]   Requires AuthorizationToken (auto_rule or human_approved),
                                 hard cap of ₹50,000, and blocks duplicate refunds
- send_email     [WRITE MESSAGE] Routine replies run freely; sensitive emails require human approval
"""

from __future__ import annotations

import math
import smtplib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Literal

from src import config
from src.config import (
    AUTO_REFUND_MAX_AMOUNT,
    FRAUD_LOW_MAX,
    FRAUD_MEDIUM_MAX,
    HARD_MAX_REFUND_AMOUNT,
    RECENT_REFUND_LOOKBACK_DAYS,
    REVIEWER_ROLE_LIMITS,
)
from src.db import get_connection, utc_now_iso
from src.llm import detect_message_risks
from src.payments import PaymentGatewayError, get_payment_gateway
from src.policy_store import query_policy


class PermissionDeniedError(PermissionError):
    """Raised when a write tool is called without the required authorization."""


class RefundLimitExceededError(ValueError):
    """Raised when a refund amount violates hard or auto-approval caps."""


class DuplicateRefundError(ValueError):
    """Raised when trying to refund an order that has already been refunded."""


class OrderNotFoundError(LookupError):
    """Raised when the referenced order does not exist."""


@dataclass(frozen=True)
class AuthorizationToken:
    """Explicit authorization passed to protected write tools."""

    source: Literal["auto_rule", "human_approved"]
    reviewer: str
    reason: str
    approved_amount: float | None = None
    reviewer_role: str = "support_lead"


# ---------------------------------------------------------------------------
# READ TOOLS (run freely)
# ---------------------------------------------------------------------------

def lookup_order(order_id: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    """[READ] Look up order details, customer info, and past refund history."""
    if not order_id:
        return None
    normalized = order_id.strip().upper()

    with get_connection(db_path) as conn:
        order_row = conn.execute(
            """
            SELECT o.order_id, o.customer_id, o.item_name, o.category, o.price,
                   o.order_date, o.delivery_date, o.status,
                   c.name AS customer_name, c.email AS customer_email,
                   c.tier AS customer_tier, c.is_flagged, c.flag_reason
            FROM orders o
            JOIN customers c ON o.customer_id = c.customer_id
            WHERE o.order_id = ?
            """,
            (normalized,),
        ).fetchone()

        if not order_row:
            return None

        existing_refund = conn.execute(
            "SELECT * FROM refunds WHERE order_id = ?",
            (normalized,),
        ).fetchone()

        past_refunds = conn.execute(
            """
            SELECT refund_id, order_id, amount, reason, claim_type, approved_by, created_at
            FROM refunds
            WHERE customer_id = ?
            ORDER BY created_at DESC
            """,
            (order_row["customer_id"],),
        ).fetchall()

        total_orders = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE customer_id = ?",
            (order_row["customer_id"],),
        ).fetchone()[0]

    order = dict(order_row)
    order["is_flagged"] = bool(order["is_flagged"])
    order["already_refunded"] = existing_refund is not None or order["status"] == "refunded"
    order["existing_refund"] = dict(existing_refund) if existing_refund else None
    order["customer_refund_history"] = [dict(r) for r in past_refunds]
    order["customer_total_orders"] = int(total_orders)
    return order


def search_policy(
    query: str,
    *,
    top_k: int = 3,
    chroma_path: Path | str | None = None,
    policy_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """[READ] Retrieve relevant refund policy sections from ChromaDB."""
    if not query or not query.strip():
        return []
    return query_policy(
        query.strip(),
        top_k=top_k,
        chroma_path=chroma_path,
        policy_path=policy_path,
    )


def check_fraud(
    *,
    order: dict[str, Any] | None,
    message: str,
    db_path: Path | str | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """[READ] Deterministic demo fraud scoring (0–100) with explainable signals."""
    score = 0
    signals: list[str] = []
    recent_refunds_count = 0
    recent_damaged_count = 0
    today = reference_date or datetime.now(timezone.utc).date()
    cutoff = (today - timedelta(days=RECENT_REFUND_LOOKBACK_DAYS)).isoformat()

    if order:
        customer_id = order["customer_id"]
        with get_connection(db_path) as conn:
            recent_rows = conn.execute(
                """
                SELECT claim_type, created_at FROM refunds
                WHERE customer_id = ? AND substr(created_at, 1, 10) >= ?
                """,
                (customer_id, cutoff),
            ).fetchall()
            total_orders = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE customer_id = ?",
                (customer_id,),
            ).fetchone()[0]
            total_refunds = conn.execute(
                "SELECT COUNT(*) FROM refunds WHERE customer_id = ?",
                (customer_id,),
            ).fetchone()[0]

        recent_refunds_count = len(recent_rows)
        recent_damaged_count = sum(
            1 for r in recent_rows if r["claim_type"] in {"damaged", "defective", "missing_parts"}
        )

        # 1. Refund velocity in last 30 days
        if recent_refunds_count >= 4:
            score += 55
            signals.append(f"Very high refund velocity ({recent_refunds_count} refunds in 30d)")
        elif recent_refunds_count >= 2:
            score += 35
            signals.append(f"High refund velocity ({recent_refunds_count} refunds in 30d)")

        # 2. Flagged account history
        if order.get("is_flagged"):
            score += 40
            signals.append(f"Flagged account: {order.get('flag_reason') or 'prior risk'}")

        # 3. Historical refund rate
        if total_refunds >= 2 and total_orders > 0 and (total_refunds / total_orders) >= 0.5:
            score += 20
            signals.append(
                f"High historical refund rate ({total_refunds}/{total_orders} orders refunded)"
            )

        # 4. Repeat damaged/missing claims
        if recent_damaged_count >= 2:
            score += 20
            signals.append(f"Repeated damaged/defective claims ({recent_damaged_count} in 30d)")

        # 5. Order value
        price = float(order.get("price") or 0)
        if price >= 10000:
            score += 25
            signals.append(f"Very high order value (₹{price:,.0f})")
        elif price >= 5000:
            score += 15
            signals.append(f"High order value (₹{price:,.0f})")

    # 6. Message-level risk signals (always checked in plain code)
    risks = detect_message_risks(message)
    if risks.prompt_injection:
        score += 30
        signals.append("Prompt injection / rule override attempt detected")
    if risks.legal_threat or risks.chargeback_threat:
        score += 25
        signals.append("Legal or bank chargeback threat detected")
    if risks.urgency_pressure:
        score += 10
        signals.append("High urgency pressure phrasing")

    score = min(100, score)
    if score <= FRAUD_LOW_MAX:
        band = "low"
    elif score <= FRAUD_MEDIUM_MAX:
        band = "medium"
    else:
        band = "high"

    return {
        "score": score,
        "band": band,
        "signals": signals,
        "recent_refunds_30d": recent_refunds_count,
        "recent_damaged_30d": recent_damaged_count,
        "message_risks": risks.matched_flags,
    }


# ---------------------------------------------------------------------------
# WRITE TOOLS (permission-gated)
# ---------------------------------------------------------------------------

def issue_refund(
    *,
    order_id: str,
    amount: float,
    reason: str,
    claim_type: str = "general_return",
    authorization: AuthorizationToken | None = None,
    idempotency_key: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """[WRITE - MONEY] Disburse a full or partial refund ONLY with valid authorization,
    RBAC role approval limit, hard system cap, and idempotency protection."""
    # 1. Permission gate
    if authorization is None or not isinstance(authorization, AuthorizationToken):
        raise PermissionDeniedError(
            "issue_refund blocked: valid AuthorizationToken is required."
        )
    if authorization.source not in {"auto_rule", "human_approved"}:
        raise PermissionDeniedError(
            f"issue_refund blocked: invalid authorization source '{authorization.source}'."
        )
    if authorization.source == "human_approved" and not authorization.reviewer.strip():
        raise PermissionDeniedError(
            "issue_refund blocked: human_approved authorization requires a reviewer name."
        )

    # 2. Numeric, RBAC & hard-cap safety checks
    if not order_id or not order_id.strip():
        raise OrderNotFoundError("Order ID must not be empty.")
    raw_amount = float(amount)
    if not math.isfinite(raw_amount):
        raise RefundLimitExceededError("Refund amount must be a valid finite number.")
    amount = round(raw_amount, 2)
    if amount <= 0:
        raise RefundLimitExceededError("Refund amount must be greater than ₹0.")

    role = authorization.reviewer_role if authorization.source == "human_approved" else "system"
    if authorization.source == "human_approved":
        if role not in REVIEWER_ROLE_LIMITS:
            raise PermissionDeniedError(
                f"issue_refund blocked: unknown reviewer role '{role}'."
            )
        role_limit = REVIEWER_ROLE_LIMITS[role]
        # Preserve clear hard-cap messaging for non-finance roles at >= ₹50,000
        if amount >= HARD_MAX_REFUND_AMOUNT and role != "finance_admin":
            raise RefundLimitExceededError(
                f"Refund amount ₹{amount:,.2f} reaches or exceeds hard system cap "
                f"₹{HARD_MAX_REFUND_AMOUNT:,.2f} for role '{role}'. Escalate to finance_admin."
            )
        if amount > role_limit:
            raise RefundLimitExceededError(
                f"Refund amount ₹{amount:,.2f} exceeds approval limit ₹{role_limit:,.2f} "
                f"for role '{role}'."
            )
    else:
        if amount >= HARD_MAX_REFUND_AMOUNT:
            raise RefundLimitExceededError(
                f"Refund amount ₹{amount:,.2f} reaches or exceeds hard system cap "
                f"₹{HARD_MAX_REFUND_AMOUNT:,.2f}. Escalate to Finance."
            )
        if amount >= AUTO_REFUND_MAX_AMOUNT:
            raise RefundLimitExceededError(
                f"Auto-rule refund ₹{amount:,.2f} exceeds auto-approval limit "
                f"(must be under ₹{AUTO_REFUND_MAX_AMOUNT:,.2f})."
            )

    if authorization.approved_amount is not None and amount > round(float(authorization.approved_amount), 2):
        raise PermissionDeniedError(
            f"Refund amount ₹{amount:,.2f} exceeds authorized amount "
            f"₹{authorization.approved_amount:,.2f}."
        )

    normalized = order_id.strip().upper()
    clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    now_iso = utc_now_iso()

    # 3. Atomic transactional check + insert (blocks double refunds & replays)
    with get_connection(db_path) as conn:
        if clean_idem:
            prior_idem = conn.execute(
                "SELECT * FROM refunds WHERE idempotency_key = ?",
                (clean_idem,),
            ).fetchone()
            if prior_idem:
                # Safe Stripe-style idempotent replay: returns original refund without charging twice
                return {
                    "refund_id": prior_idem["refund_id"],
                    "order_id": prior_idem["order_id"],
                    "customer_id": prior_idem["customer_id"],
                    "amount": float(prior_idem["amount"]),
                    "approved_by": prior_idem["approved_by"],
                    "approval_source": prior_idem["approval_source"],
                    "reviewer_role": prior_idem["reviewer_role"],
                    "idempotency_key": clean_idem,
                    "gateway_provider": prior_idem["gateway_provider"],
                    "gateway_txn_id": prior_idem["gateway_txn_id"],
                    "created_at": prior_idem["created_at"],
                    "status": "idempotent_replay",
                }

        order_row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?",
            (normalized,),
        ).fetchone()
        if not order_row:
            raise OrderNotFoundError(f"Order {normalized} not found.")

        order_price = round(float(order_row["price"]), 2)
        if amount > order_price:
            raise RefundLimitExceededError(
                f"Refund amount ₹{amount:,.2f} exceeds order price ₹{order_price:,.2f}."
            )

        if order_row["status"] == "cancelled":
            raise ValueError(f"Order {normalized} is cancelled and cannot be refunded.")
        if order_row["status"] == "in_transit":
            raise ValueError(f"Order {normalized} is still in transit and cannot be refunded yet.")

        existing = conn.execute(
            "SELECT refund_id FROM refunds WHERE order_id = ?",
            (normalized,),
        ).fetchone()
        if existing or order_row["status"] == "refunded":
            raise DuplicateRefundError(f"Order {normalized} has already been refunded.")

        # Execute refund via configured payment gateway adapter (default: sandbox)
        gateway = get_payment_gateway()
        try:
            charge = gateway.create_refund(
                order_id=normalized,
                amount_inr=amount,
                reason=reason,
                idempotency_key=clean_idem,
            )
        except PaymentGatewayError as exc:
            raise RuntimeError(str(exc)) from exc

        cursor = conn.execute(
            """
            INSERT INTO refunds (
                order_id, customer_id, amount, reason, claim_type,
                approved_by, approval_source, reviewer_role, idempotency_key,
                gateway_provider, gateway_txn_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                normalized,
                order_row["customer_id"],
                amount,
                reason,
                claim_type,
                authorization.reviewer,
                authorization.source,
                role,
                clean_idem,
                charge.provider,
                charge.transaction_id,
                now_iso,
            ),
        )
        conn.execute(
            "UPDATE orders SET status = 'refunded' WHERE order_id = ?",
            (normalized,),
        )
        refund_id = cursor.lastrowid

    return {
        "refund_id": refund_id,
        "order_id": normalized,
        "customer_id": order_row["customer_id"],
        "amount": amount,
        "is_partial": amount < order_price,
        "approved_by": authorization.reviewer,
        "approval_source": authorization.source,
        "reviewer_role": role,
        "idempotency_key": clean_idem,
        "gateway_provider": charge.provider,
        "gateway_txn_id": charge.transaction_id,
        "created_at": now_iso,
        "status": "issued",
    }


def _deliver_via_smtp(*, to_email: str, subject: str, body: str) -> None:
    """Send an email over TLS SMTP (Gmail App Password or any SMTP relay)."""
    if not config.SMTP_USER or not config.SMTP_PASSWORD:
        raise RuntimeError(
            "EMAIL_PROVIDER=smtp requires SMTP_USER and SMTP_PASSWORD in .env."
        )
    if config.EMAIL_ALLOWLIST and to_email.strip().lower() not in config.EMAIL_ALLOWLIST:
        raise PermissionDeniedError(
            f"Live SMTP blocked: '{to_email}' is not in EMAIL_ALLOWLIST."
        )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.EMAIL_FROM or config.SMTP_USER
    msg["To"] = to_email
    msg.set_content(body)

    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=15) as server:
        server.starttls()
        server.login(config.SMTP_USER, config.SMTP_PASSWORD)
        server.send_message(msg)


def send_email(
    *,
    to_email: str,
    subject: str,
    body: str,
    sensitivity: Literal["routine", "sensitive"] = "routine",
    authorization: AuthorizationToken | None = None,
    order_id: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """[WRITE - MESSAGE] Send email via sandbox (default) or live TLS SMTP.

    Routine replies may run automatically; sensitive emails (rejections, fraud,
    legal threats, high-value decisions) require human approval. Every message is
    also recorded in SQLite `sent_emails` for full auditability.
    """
    if sensitivity not in {"routine", "sensitive"}:
        raise ValueError(f"Unknown email sensitivity '{sensitivity}'.")

    if sensitivity == "sensitive":
        if (
            authorization is None
            or authorization.source != "human_approved"
            or not authorization.reviewer.strip()
        ):
            raise PermissionDeniedError(
                "send_email blocked: sensitive emails require human_approved authorization."
            )
        approved_by = authorization.reviewer
    else:
        approved_by = authorization.reviewer if authorization else "auto_rule"

    provider = (config.EMAIL_PROVIDER or "sandbox").strip().lower()
    delivery_status = "sent_sandbox"
    if provider == "smtp":
        _deliver_via_smtp(to_email=to_email, subject=subject, body=body)
        delivery_status = "sent_smtp"

    now_iso = utc_now_iso()
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO sent_emails (to_email, subject, body, sensitivity, approved_by, order_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (to_email, subject, body, sensitivity, approved_by, order_id, now_iso),
        )
        email_id = cursor.lastrowid

    return {
        "email_id": email_id,
        "to_email": to_email,
        "subject": subject,
        "sensitivity": sensitivity,
        "approved_by": approved_by,
        "provider": provider,
        "status": delivery_status,
        "created_at": now_iso,
    }
