"""Central configuration and demo policy thresholds.

All rupee amounts, day windows, and risk scores below are example values
for this demonstration project using synthetic data.
"""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"

DEFAULT_DB_PATH = Path(os.getenv("REFUND_DB_PATH", str(DATA_DIR / "refund_agent.db")))
DEFAULT_CHROMA_PATH = Path(os.getenv("CHROMA_PATH", str(DATA_DIR / "chroma_db")))
POLICY_FILE_PATH = DATA_DIR / "refund_policy.md"

# LLM configuration (defaults to offline deterministic FakeLLM)
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "fake").strip().lower()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()

# --- Deterministic demo decision thresholds (plain code rules) ---
# Currency: INR (₹)
AUTO_REFUND_MAX_AMOUNT = 2000.0        # strictly under ₹2,000 for auto-approve
HARD_MAX_REFUND_AMOUNT = 50000.0       # hard cap enforced inside issue_refund tool
AUTO_REFUND_WINDOW_DAYS = 7            # 0–7 days eligible for auto-approve
ELECTRONICS_MAX_WINDOW_DAYS = 14       # electronics past 14 days -> reject (after human check)
STANDARD_MAX_WINDOW_DAYS = 30          # all other items past 30 days -> reject (after human check)
MAX_RECENT_REFUNDS_FOR_AUTO = 2        # must have strictly fewer than 2 refunds in past 30 days
RECENT_REFUND_LOOKBACK_DAYS = 30

# Fraud score bands (0–100)
FRAUD_LOW_MAX = 29                     # 0–29 = low, eligible for auto-approve
FRAUD_MEDIUM_MAX = 59                  # 30–59 = medium, escalate; 60–100 = high, escalate

# Non-refundable categories
NON_REFUNDABLE_CATEGORIES = frozenset({
    "digital_gift_card",
    "final_sale",
    "perishable_opened",
    "hygiene_opened",
})

ELECTRONICS_CATEGORIES = frozenset({"electronics"})

COVERED_ROUTINE_REASONS = frozenset({
    "damaged",
    "defective",
    "wrong_item",
    "missing_parts",
    "unopened_return",
    "general_return",
})

EXCLUDED_REASONS = frozenset({
    "accidental_damage",
    "misuse",
})

# API / UI / Optional Auth
API_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "").strip()  # Optional: leave blank for open local demo

# Reviewer RBAC approval limits (INR)
REVIEWER_ROLE_LIMITS: dict[str, float] = {
    "support_l1": 10000.0,     # Tier-1 support: up to ₹10,000
    "support_lead": 49999.99,  # Support lead: below hard system cap (₹50,000)
    "finance_admin": 500000.0, # Finance admin: handles ₹50,000+ escalations (still <= order price)
}

# --- Real-world Email Delivery (default: safe SQLite sandbox) ---
EMAIL_PROVIDER = os.getenv("EMAIL_PROVIDER", "sandbox").strip().lower()  # "sandbox" | "smtp"
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
EMAIL_FROM = os.getenv("EMAIL_FROM", SMTP_USER).strip()
# Optional comma-separated allowlist (e.g. "you@gmail.com,qa@example.com") to prevent accidental live emails
EMAIL_ALLOWLIST = frozenset(
    e.strip().lower()
    for e in os.getenv("EMAIL_ALLOWLIST", "").split(",")
    if e.strip()
)

# --- Real-world Payment Gateway Adapter (default: safe sandbox) ---
PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "sandbox").strip().lower()  # "sandbox" | "stripe_test" | "razorpay_test"
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "").strip()


