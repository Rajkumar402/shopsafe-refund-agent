"""Pluggable payment gateway adapter for real-world refund disbursement.

Supported providers (via PAYMENT_PROVIDER env var):
- "sandbox"       (default) — safe offline mock returning deterministic `txn_sandbox_...` IDs
- "stripe_test"   — calls Stripe Refunds REST API using STRIPE_SECRET_KEY (test mode recommended)
- "razorpay_test" — calls Razorpay Refunds REST API using RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET

IMPORTANT: Keep PAYMENT_PROVIDER=sandbox for pytest, CI, and local demos.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Protocol

import httpx

from src import config


class PaymentGatewayError(RuntimeError):
    """Raised when a payment gateway refund call fails or is misconfigured."""


@dataclass(frozen=True)
class RefundChargeResult:
    provider: str
    transaction_id: str
    status: str


class PaymentGateway(Protocol):
    name: str

    def create_refund(
        self,
        *,
        order_id: str,
        amount_inr: float,
        reason: str,
        idempotency_key: str | None = None,
    ) -> RefundChargeResult: ...


class SandboxPaymentGateway:
    name = "sandbox"

    def create_refund(
        self,
        *,
        order_id: str,
        amount_inr: float,
        reason: str,
        idempotency_key: str | None = None,
    ) -> RefundChargeResult:
        token = (idempotency_key or uuid.uuid4().hex[:12]).replace("-", "")[:12]
        return RefundChargeResult(
            provider=self.name,
            transaction_id=f"txn_sandbox_{order_id.lower()}_{token}",
            status="succeeded",
        )


class StripeTestPaymentGateway:
    """Stripe test-mode refund adapter (requires payment_intent mapping in production)."""

    name = "stripe_test"

    def __init__(self, secret_key: str) -> None:
        if not secret_key:
            raise PaymentGatewayError(
                "PAYMENT_PROVIDER=stripe_test requires STRIPE_SECRET_KEY in .env."
            )
        self.secret_key = secret_key

    def create_refund(
        self,
        *,
        order_id: str,
        amount_inr: float,
        reason: str,
        idempotency_key: str | None = None,
    ) -> RefundChargeResult:
        # In production, look up the real Stripe PaymentIntent ID stored on the order row.
        headers = {"Authorization": f"Bearer {self.secret_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        data = {
            "amount": int(round(amount_inr * 100)),  # INR paise
            "metadata[order_id]": order_id,
            "metadata[reason]": reason[:450],
        }
        try:
            resp = httpx.post(
                "https://api.stripe.com/v1/refunds",
                headers=headers,
                data=data,
                timeout=15.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            return RefundChargeResult(
                provider=self.name,
                transaction_id=str(payload.get("id", "")),
                status=str(payload.get("status", "succeeded")),
            )
        except Exception as exc:
            raise PaymentGatewayError(f"Stripe refund failed for {order_id}: {exc}") from exc


class RazorpayTestPaymentGateway:
    """Razorpay test-mode refund adapter (requires payment_id mapping in production)."""

    name = "razorpay_test"

    def __init__(self, key_id: str, key_secret: str) -> None:
        if not key_id or not key_secret:
            raise PaymentGatewayError(
                "PAYMENT_PROVIDER=razorpay_test requires RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in .env."
            )
        self.key_id = key_id
        self.key_secret = key_secret

    def create_refund(
        self,
        *,
        order_id: str,
        amount_inr: float,
        reason: str,
        idempotency_key: str | None = None,
    ) -> RefundChargeResult:
        # In production, replace `order_id` with the real Razorpay `pay_...` payment ID stored on the order.
        body = {
            "amount": int(round(amount_inr * 100)),  # INR paise
            "speed": "normal",
            "notes": {"order_id": order_id, "reason": reason[:200]},
            "receipt": (idempotency_key or f"ref-{order_id}")[:40],
        }
        try:
            resp = httpx.post(
                f"https://api.razorpay.com/v1/payments/{order_id}/refund",
                auth=(self.key_id, self.key_secret),
                json=body,
                timeout=15.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            return RefundChargeResult(
                provider=self.name,
                transaction_id=str(payload.get("id", "")),
                status=str(payload.get("status", "processed")),
            )
        except Exception as exc:
            raise PaymentGatewayError(f"Razorpay refund failed for {order_id}: {exc}") from exc


def get_payment_gateway(provider: str | None = None) -> PaymentGateway:
    selected = (provider or config.PAYMENT_PROVIDER or "sandbox").strip().lower()
    if selected == "stripe_test":
        return StripeTestPaymentGateway(config.STRIPE_SECRET_KEY)
    if selected == "razorpay_test":
        return RazorpayTestPaymentGateway(config.RAZORPAY_KEY_ID, config.RAZORPAY_KEY_SECRET)
    return SandboxPaymentGateway()
