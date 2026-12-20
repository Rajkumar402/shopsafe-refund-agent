"""SQLite database layer with synthetic customers, orders, refunds, logs, and reviews.

All data is 100% fake for demo and evaluation purposes.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from src.config import DEFAULT_DB_PATH


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'standard',
    is_flagged INTEGER NOT NULL DEFAULT 0,
    flag_reason TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    item_name TEXT NOT NULL,
    category TEXT NOT NULL,
    price REAL NOT NULL,
    order_date TEXT NOT NULL,
    delivery_date TEXT,
    status TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

CREATE TABLE IF NOT EXISTS refunds (
    refund_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL UNIQUE,
    customer_id TEXT NOT NULL,
    amount REAL NOT NULL,
    reason TEXT NOT NULL,
    claim_type TEXT NOT NULL DEFAULT 'general_return',
    approved_by TEXT NOT NULL,
    approval_source TEXT NOT NULL,
    reviewer_role TEXT NOT NULL DEFAULT 'system',
    idempotency_key TEXT UNIQUE,
    gateway_provider TEXT NOT NULL DEFAULT 'sandbox',
    gateway_txn_id TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id),
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

CREATE TABLE IF NOT EXISTS pending_reviews (
    thread_id TEXT PRIMARY KEY,
    order_id TEXT,
    customer_id TEXT,
    customer_email TEXT,
    customer_message TEXT NOT NULL,
    recommended_decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    fraud_score INTEGER NOT NULL,
    fraud_band TEXT NOT NULL,
    policy_snippets TEXT NOT NULL,
    order_snapshot TEXT,
    draft_email TEXT,
    claim_type TEXT NOT NULL DEFAULT 'general_return',
    triggered_rules TEXT NOT NULL DEFAULT '[]',
    rule_checks TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    reviewer TEXT,
    reviewer_role TEXT,
    reviewer_note TEXT,
    final_action TEXT,
    approved_amount REAL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    order_id TEXT,
    step TEXT NOT NULL,
    action TEXT NOT NULL,
    decision TEXT,
    reason TEXT,
    actor TEXT NOT NULL,
    duration_ms REAL,
    details_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sent_emails (
    email_id INTEGER PRIMARY KEY AUTOINCREMENT,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    sensitivity TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    order_id TEXT,
    created_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def mask_email(email: str | None) -> str:
    """Mask customer email for PII-safe audit logs (e.g. aa***@example.com)."""
    if not email or "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{domain}"


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


@contextmanager
def get_connection(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    path = Path(db_path) if db_path else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str | None = None) -> None:
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        # Lightweight forward migrations for pre-existing demo SQLite files
        _ensure_column(conn, "refunds", "reviewer_role", "TEXT NOT NULL DEFAULT 'system'")
        _ensure_column(conn, "refunds", "idempotency_key", "TEXT")
        _ensure_column(conn, "refunds", "gateway_provider", "TEXT NOT NULL DEFAULT 'sandbox'")
        _ensure_column(conn, "refunds", "gateway_txn_id", "TEXT")
        _ensure_column(conn, "pending_reviews", "claim_type", "TEXT NOT NULL DEFAULT 'general_return'")
        _ensure_column(conn, "pending_reviews", "triggered_rules", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "pending_reviews", "rule_checks", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "pending_reviews", "reviewer_role", "TEXT")
        _ensure_column(conn, "pending_reviews", "approved_amount", "REAL")
        _ensure_column(conn, "audit_logs", "duration_ms", "REAL")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_refunds_idempotency_key "
            "ON refunds(idempotency_key) WHERE idempotency_key IS NOT NULL"
        )


def _seed_data(today: date) -> tuple[list[tuple], list[tuple], list[tuple]]:
    def d(days_ago: int) -> str:
        return (today - timedelta(days=days_ago)).isoformat()

    customers = [
        ("C01", "Aarav Sharma", "aarav.sharma@example.com", "standard", 0, ""),
        ("C02", "Priya Nair", "priya.nair@example.com", "standard", 0, ""),
        ("C03", "Rohan Verma", "rohan.verma@example.com", "standard", 0, ""),
        ("C04", "Meera Patel", "meera.patel@example.com", "standard", 0, ""),
        ("C05", "Kabir Iyer", "kabir.iyer@example.com", "standard", 0, ""),
        ("C06", "Ananya Rao", "ananya.rao@example.com", "standard", 0, ""),
        ("C07", "Vikram Mehta", "vikram.mehta@example.com", "standard", 0, ""),
        ("C08", "Deepak Joshi", "deepak.joshi@example.com", "standard", 1, "Prior payment chargeback dispute"),
        ("C09", "Neha Kulkarni", "neha.kulkarni@example.com", "standard", 0, ""),
        ("C10", "Siddharth Bose", "siddharth.bose@example.com", "vip", 0, ""),
    ]

    # 45 orders (A101-A145) covering routine, boundary, high-value, hard-cap,
    # late, non-refundable, duplicate, in-transit, cancelled, and suspicious histories.
    orders = [
        # --- Safe auto-approve eligible (< ₹2,000, <= 7 days, clean customers) ---
        ("A101", "C01", "Wireless Headphones", "electronics", 1499.0, d(6), d(3), "delivered"),
        ("A102", "C02", "USB-C Fast Charger", "accessories", 799.0, d(5), d(2), "delivered"),
        ("A103", "C03", "Cotton Crew T-Shirt", "apparel", 649.0, d(8), d(5), "delivered"),
        ("A104", "C04", "Ceramic Coffee Mug Set", "home", 899.0, d(4), d(1), "delivered"),
        ("A105", "C05", "Python Crash Course Book", "books", 599.0, d(9), d(6), "delivered"),
        ("A106", "C06", "Bluetooth Earbuds Case", "accessories", 499.0, d(7), d(4), "delivered"),
        ("A107", "C01", "Stainless Water Bottle", "home", 699.0, d(6), d(3), "delivered"),
        ("A108", "C03", "Mechanical Keyboard Keycaps", "accessories", 1199.0, d(5), d(2), "delivered"),
        ("A109", "C04", "Running Socks Pack", "apparel", 449.0, d(10), d(7), "delivered"),
        ("A110", "C05", "Smart LED Bulb", "electronics", 549.0, d(4), d(1), "delivered"),
        ("A111", "C06", "Hardcover Notebook", "books", 349.0, d(8), d(5), "delivered"),
        ("A112", "C10", "Aluminum Phone Stand", "accessories", 1299.0, d(7), d(4), "delivered"),
        ("A113", "C01", "Mini Desk Lamp", "home", 1899.0, d(5), d(2), "delivered"),
        ("A114", "C04", "Wired Studio Earphones", "electronics", 1999.0, d(6), d(3), "delivered"),
        ("A115", "C05", "Linen Pillow Cover", "home", 950.0, d(9), d(6), "delivered"),
        ("A116", "C03", "Canvas Tote Bag", "apparel", 750.0, d(5), d(2), "delivered"),
        ("A117", "C06", "HDMI Braided Cable", "accessories", 399.0, d(7), d(4), "delivered"),
        ("A118", "C02", "Everyday Meals Cookbook", "books", 699.0, d(8), d(5), "delivered"),
        # --- High-value (>= ₹2,000; A124 exceeds hard cap ₹50,000) ---
        ("A119", "C10", "Mechanical Gaming Keyboard", "electronics", 4499.0, d(6), d(3), "delivered"),
        ("A120", "C01", "Noise-Cancelling Headphones Pro", "electronics", 12999.0, d(5), d(2), "delivered"),
        ("A121", "C03", "Espresso Coffee Maker", "home", 8500.0, d(7), d(4), "delivered"),
        ("A122", "C10", "4K Ultrawide Monitor", "electronics", 38000.0, d(6), d(3), "delivered"),
        ("A123", "C04", "Designer Winter Coat", "apparel", 2000.0, d(5), d(2), "delivered"),
        ("A124", "C10", "Workstation Laptop Pro", "electronics", 62000.0, d(5), d(2), "delivered"),
        # --- Return window boundary cases ---
        ("A125", "C03", "Bluetooth Speaker Mini", "electronics", 1299.0, d(14), d(10), "delivered"),
        ("A126", "C04", "Cotton Bedsheet Queen", "home", 1199.0, d(22), d(18), "delivered"),
        ("A127", "C05", "Smart Fitness Band", "electronics", 1499.0, d(24), d(20), "delivered"),
        ("A128", "C06", "Travel Backpack", "apparel", 1299.0, d(49), d(45), "delivered"),
        ("A129", "C01", "Paperback Novel Box Set", "books", 899.0, d(39), d(35), "delivered"),
        # --- Non-refundable categories ---
        ("A130", "C03", "Digital Gift Card INR 1000", "digital_gift_card", 1000.0, d(1), d(1), "delivered"),
        ("A131", "C04", "Clearance Hoodie Final Sale", "final_sale", 899.0, d(5), d(2), "delivered"),
        ("A132", "C05", "Artisan Coffee Beans Pack", "perishable_opened", 649.0, d(5), d(2), "delivered"),
        ("A133", "C06", "Skincare Vitamin C Serum", "hygiene_opened", 1199.0, d(6), d(3), "delivered"),
        # --- Duplicate / suspicious / status edge cases ---
        ("A134", "C02", "Mouse Pad XL", "accessories", 499.0, d(16), d(12), "refunded"),
        ("A135", "C07", "Portable SSD Cable", "accessories", 599.0, d(5), d(2), "delivered"),
        ("A136", "C08", "Wireless Optical Mouse", "electronics", 999.0, d(5), d(2), "delivered"),
        ("A137", "C09", "Glass Water Carafe", "home", 849.0, d(5), d(2), "delivered"),
        ("A138", "C03", "Desk Organizer Tray", "home", 799.0, d(3), None, "in_transit"),
        ("A139", "C04", "Phone Screen Protector", "accessories", 399.0, d(4), None, "cancelled"),
        ("A140", "C05", "USB Hub 4-Port", "accessories", 1099.0, d(11), d(8), "refunded"),
        # --- Historical refunded orders giving C07 (3 refunds) & C09 (2 damaged refunds) ---
        ("A141", "C07", "Tabletop Phone Tripod", "accessories", 749.0, d(10), d(8), "refunded"),
        ("A142", "C07", "Cotton Polo Shirt", "apparel", 899.0, d(18), d(15), "refunded"),
        ("A143", "C07", "Reading Desk Light", "home", 699.0, d(25), d(22), "refunded"),
        ("A144", "C09", "Ceramic Tea Cup Pair", "home", 599.0, d(12), d(10), "refunded"),
        ("A145", "C09", "Borosilicate Food Jar", "home", 649.0, d(20), d(17), "refunded"),
    ]

    refunds = [
        ("A134", "C02", 499.0, "Arrived torn", "damaged", "auto_rule", "auto_rule", f"{d(10)}T10:00:00+00:00"),
        ("A140", "C05", 1099.0, "Port not working", "defective", "auto_rule", "auto_rule", f"{d(6)}T09:15:00+00:00"),
        ("A141", "C07", 749.0, "Loose leg", "defective", "auto_rule", "auto_rule", f"{d(7)}T11:30:00+00:00"),
        ("A142", "C07", 899.0, "Size mismatch", "general_return", "reviewer_ops", "human_approved", f"{d(14)}T14:20:00+00:00"),
        ("A143", "C07", 699.0, "Flickering light", "defective", "auto_rule", "auto_rule", f"{d(20)}T16:45:00+00:00"),
        ("A144", "C09", 599.0, "Handle chipped", "damaged", "auto_rule", "auto_rule", f"{d(9)}T08:10:00+00:00"),
        ("A145", "C09", 649.0, "Lid cracked on arrival", "damaged", "auto_rule", "auto_rule", f"{d(16)}T12:05:00+00:00"),
    ]
    return customers, orders, refunds


def seed_db(
    db_path: Path | str | None = None,
    *,
    reset: bool = False,
    reference_date: date | None = None,
) -> None:
    """Create schema and seed fake customers, orders, and historical refunds."""
    path = Path(db_path) if db_path else DEFAULT_DB_PATH
    if reset and path.exists():
        path.unlink()

    init_db(path)
    today = reference_date or datetime.now(timezone.utc).date()
    customers, orders, refunds = _seed_data(today)

    with get_connection(path) as conn:
        existing = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        if existing > 0 and not reset:
            return

        conn.executemany(
            """
            INSERT OR IGNORE INTO customers (customer_id, name, email, tier, is_flagged, flag_reason)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            customers,
        )
        conn.executemany(
            """
            INSERT OR IGNORE INTO orders (order_id, customer_id, item_name, category, price, order_date, delivery_date, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            orders,
        )
        conn.executemany(
            """
            INSERT OR IGNORE INTO refunds (order_id, customer_id, amount, reason, claim_type, approved_by, approval_source, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            refunds,
        )


def log_audit_event(
    *,
    thread_id: str,
    step: str,
    action: str,
    actor: str,
    order_id: str | None = None,
    decision: str | None = None,
    reason: str | None = None,
    duration_ms: float | None = None,
    details: dict[str, Any] | None = None,
    db_path: Path | str | None = None,
) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO audit_logs (
                thread_id, order_id, step, action, decision, reason,
                actor, duration_ms, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thread_id,
                order_id,
                step,
                action,
                decision,
                reason,
                actor,
                round(float(duration_ms), 2) if duration_ms is not None else None,
                json.dumps(details or {}, ensure_ascii=False),
                utc_now_iso(),
            ),
        )


def save_pending_review(
    *,
    thread_id: str,
    order_id: str | None,
    customer_id: str | None,
    customer_email: str | None,
    customer_message: str,
    recommended_decision: str,
    reason: str,
    fraud_score: int,
    fraud_band: str,
    policy_snippets: list[dict[str, Any]],
    order_snapshot: dict[str, Any] | None,
    draft_email: str,
    claim_type: str = "general_return",
    triggered_rules: list[str] | None = None,
    rule_checks: list[dict[str, Any]] | None = None,
    db_path: Path | str | None = None,
) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO pending_reviews (
                thread_id, order_id, customer_id, customer_email, customer_message,
                recommended_decision, reason, fraud_score, fraud_band,
                policy_snippets, order_snapshot, draft_email,
                claim_type, triggered_rules, rule_checks, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                thread_id,
                order_id,
                customer_id,
                customer_email,
                customer_message,
                recommended_decision,
                reason,
                fraud_score,
                fraud_band,
                json.dumps(policy_snippets, ensure_ascii=False),
                json.dumps(order_snapshot, ensure_ascii=False) if order_snapshot else None,
                draft_email,
                claim_type,
                json.dumps(triggered_rules or [], ensure_ascii=False),
                json.dumps(rule_checks or [], ensure_ascii=False),
                utc_now_iso(),
            ),
        )


def resolve_pending_review(
    *,
    thread_id: str,
    reviewer: str,
    reviewer_note: str,
    final_action: str,
    reviewer_role: str = "support_lead",
    approved_amount: float | None = None,
    db_path: Path | str | None = None,
) -> None:
    status_map = {
        "approved": "approved",
        "rejected": "rejected",
        "blocked": "blocked",
    }
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE pending_reviews
            SET status = ?, reviewer = ?, reviewer_role = ?, reviewer_note = ?,
                final_action = ?, approved_amount = ?, resolved_at = ?
            WHERE thread_id = ?
            """,
            (
                status_map.get(final_action, "rejected"),
                reviewer,
                reviewer_role,
                reviewer_note,
                final_action,
                round(float(approved_amount), 2) if approved_amount is not None else None,
                utc_now_iso(),
                thread_id,
            ),
        )


def _hydrate_review_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["policy_snippets"] = json.loads(item.get("policy_snippets") or "[]")
    item["order_snapshot"] = (
        json.loads(item["order_snapshot"]) if item.get("order_snapshot") else None
    )
    item["triggered_rules"] = json.loads(item.get("triggered_rules") or "[]")
    item["rule_checks"] = json.loads(item.get("rule_checks") or "[]")
    return item


def list_pending_reviews(
    *,
    status: str = "pending",
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        if status == "all":
            rows = conn.execute(
                "SELECT * FROM pending_reviews ORDER BY created_at DESC"
            ).fetchall()
        else:
            # Priority-order pending queue: highest fraud score first, then newest
            rows = conn.execute(
                "SELECT * FROM pending_reviews WHERE status = ? ORDER BY fraud_score DESC, created_at DESC",
                (status,),
            ).fetchall()
    return [_hydrate_review_row(row) for row in rows]


def get_pending_review(
    thread_id: str,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM pending_reviews WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
    if not row:
        return None
    return _hydrate_review_row(row)


def list_audit_logs(
    *,
    limit: int = 200,
    thread_id: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        if thread_id:
            rows = conn.execute(
                "SELECT * FROM audit_logs WHERE thread_id = ? ORDER BY log_id ASC LIMIT ?",
                (thread_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY log_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    items = []
    for row in rows:
        d = dict(row)
        d["details"] = json.loads(d.pop("details_json") or "{}")
        items.append(d)
    return items


def list_orders(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT o.*, c.name AS customer_name, c.email AS customer_email, c.is_flagged,
                   r.refund_id, r.amount AS refunded_amount, r.approved_by AS refund_approved_by
            FROM orders o
            JOIN customers c ON o.customer_id = c.customer_id
            LEFT JOIN refunds r ON o.order_id = r.order_id
            ORDER BY o.order_id ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def list_sent_emails(
    *,
    limit: int = 100,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM sent_emails ORDER BY email_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


ORDER_CSV_COLUMNS = (
    "order_id",
    "customer_id",
    "customer_name",
    "customer_email",
    "item_name",
    "category",
    "price",
    "order_date",
    "delivery_date",
    "status",
)
VALID_ORDER_STATUSES = frozenset({"delivered", "in_transit", "cancelled", "refunded"})


def import_orders_csv(
    csv_text: str,
    *,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Validate and upsert real products/orders + customers from a CSV string.

    Safe to re-run (idempotent upsert). Returns counts and per-row errors.
    """
    init_db(db_path)
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    fieldnames = set(reader.fieldnames or [])
    missing = [col for col in ORDER_CSV_COLUMNS if col not in fieldnames]
    if missing:
        return {
            "imported": 0,
            "skipped": 0,
            "errors": [f"Missing required CSV column(s): {', '.join(missing)}"],
        }

    imported = 0
    skipped = 0
    errors: list[str] = []

    with get_connection(db_path) as conn:
        for idx, row in enumerate(reader, start=2):
            order_id = (row.get("order_id") or "").strip().upper()
            customer_id = (row.get("customer_id") or "").strip().upper()
            customer_name = (row.get("customer_name") or "").strip()
            customer_email = (row.get("customer_email") or "").strip()
            item_name = (row.get("item_name") or "").strip()
            category = (row.get("category") or "").strip().lower()
            order_date_str = (row.get("order_date") or "").strip()
            delivery_date_str = (row.get("delivery_date") or "").strip() or None
            status = (row.get("status") or "").strip().lower()

            if not order_id or not customer_id or not customer_name or not item_name or not category:
                skipped += 1
                errors.append(f"Row {idx}: missing required field(s).")
                continue
            if "@" not in customer_email:
                skipped += 1
                errors.append(f"Row {idx} ({order_id}): invalid customer_email '{customer_email}'.")
                continue
            try:
                price = round(float(row.get("price") or 0), 2)
                if price <= 0:
                    raise ValueError("price must be > 0")
            except ValueError:
                skipped += 1
                errors.append(f"Row {idx} ({order_id}): invalid price '{row.get('price')}'.")
                continue
            try:
                date.fromisoformat(order_date_str)
                if delivery_date_str:
                    date.fromisoformat(delivery_date_str)
            except ValueError:
                skipped += 1
                errors.append(f"Row {idx} ({order_id}): dates must be ISO format YYYY-MM-DD.")
                continue
            if status not in VALID_ORDER_STATUSES:
                skipped += 1
                errors.append(
                    f"Row {idx} ({order_id}): invalid status '{status}' "
                    f"(allowed: {', '.join(sorted(VALID_ORDER_STATUSES))})."
                )
                continue

            is_flagged = 1 if str(row.get("is_flagged") or "").strip().lower() in {"1", "true", "yes"} else 0
            flag_reason = (row.get("flag_reason") or "").strip()
            tier = (row.get("tier") or "standard").strip().lower() or "standard"

            conn.execute(
                """
                INSERT INTO customers (customer_id, name, email, tier, is_flagged, flag_reason)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(customer_id) DO UPDATE SET
                    name = excluded.name,
                    email = excluded.email
                """,
                (customer_id, customer_name, customer_email, tier, is_flagged, flag_reason),
            )
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, customer_id, item_name, category, price,
                    order_date, delivery_date, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    customer_id = excluded.customer_id,
                    item_name = excluded.item_name,
                    category = excluded.category,
                    price = excluded.price,
                    order_date = excluded.order_date,
                    delivery_date = excluded.delivery_date,
                    status = excluded.status
                """,
                (order_id, customer_id, item_name, category, price, order_date_str, delivery_date_str, status),
            )
            imported += 1

    return {"imported": imported, "skipped": skipped, "errors": errors}


def get_stats(db_path: Path | str | None = None) -> dict[str, Any]:
    with get_connection(db_path) as conn:
        total_orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        total_refunds = conn.execute("SELECT COUNT(*) FROM refunds").fetchone()[0]
        refunded_amount = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM refunds"
        ).fetchone()[0]
        pending_count = conn.execute(
            "SELECT COUNT(*) FROM pending_reviews WHERE status = 'pending'"
        ).fetchone()[0]
        approved_reviews = conn.execute(
            "SELECT COUNT(*) FROM pending_reviews WHERE status = 'approved'"
        ).fetchone()[0]
        rejected_reviews = conn.execute(
            "SELECT COUNT(*) FROM pending_reviews WHERE status = 'rejected'"
        ).fetchone()[0]
        blocked_reviews = conn.execute(
            "SELECT COUNT(*) FROM pending_reviews WHERE status = 'blocked'"
        ).fetchone()[0]
        emails_sent = conn.execute("SELECT COUNT(*) FROM sent_emails").fetchone()[0]
        auto_approved_count = conn.execute(
            "SELECT COUNT(*) FROM refunds WHERE approval_source = 'auto_rule'"
        ).fetchone()[0]
    return {
        "total_orders": total_orders,
        "total_refunds": total_refunds,
        "auto_approved_refunds": auto_approved_count,
        "total_refunded_amount": round(float(refunded_amount), 2),
        "pending_reviews": pending_count,
        "approved_reviews": approved_reviews,
        "rejected_reviews": rejected_reviews,
        "blocked_reviews": blocked_reviews,
        "emails_sent": emails_sent,
    }


def get_analytics(db_path: Path | str | None = None) -> dict[str, Any]:
    """Return operational metrics for the SaaS Overview dashboard."""
    base = get_stats(db_path)
    with get_connection(db_path) as conn:
        decision_rows = conn.execute(
            """
            SELECT decision, COUNT(*) AS cnt
            FROM audit_logs
            WHERE step = 'decide' AND decision IS NOT NULL
            GROUP BY decision
            """
        ).fetchall()
        fraud_rows = conn.execute(
            """
            SELECT fraud_band, COUNT(*) AS cnt
            FROM pending_reviews
            GROUP BY fraud_band
            """
        ).fetchall()
        rejected_rows = conn.execute(
            "SELECT order_snapshot FROM pending_reviews WHERE status IN ('rejected', 'blocked')"
        ).fetchall()
        resolved_rows = conn.execute(
            """
            SELECT recommended_decision, status FROM pending_reviews
            WHERE status IN ('approved', 'rejected')
            """
        ).fetchall()
        latency_rows = conn.execute(
            """
            SELECT step, AVG(duration_ms) AS avg_ms, COUNT(*) AS cnt
            FROM audit_logs
            WHERE duration_ms IS NOT NULL
            GROUP BY step
            ORDER BY avg_ms DESC
            """
        ).fetchall()

    prevented_amount = 0.0
    for row in rejected_rows:
        if row["order_snapshot"]:
            snap = json.loads(row["order_snapshot"])
            prevented_amount += float(snap.get("price") or 0.0)

    agreed = 0
    total_resolved = len(resolved_rows)
    for row in resolved_rows:
        rec = row["recommended_decision"]
        status = row["status"]
        if (rec == "reject" and status == "rejected") or (rec == "auto_approve" and status == "approved"):
            agreed += 1
        elif rec == "escalate":
            # Escalations defer judgment to human; count separately as neutral agreement
            agreed += 1

    decision_counts = {r["decision"]: int(r["cnt"]) for r in decision_rows}
    fraud_bands = {r["fraud_band"]: int(r["cnt"]) for r in fraud_rows}
    step_latencies = [
        {"step": r["step"], "avg_ms": round(float(r["avg_ms"]), 2), "runs": int(r["cnt"])}
        for r in latency_rows
    ]
    total_decisions = sum(decision_counts.values())
    auto_pct = (
        round((decision_counts.get("auto_approve", 0) / total_decisions) * 100, 1)
        if total_decisions
        else 0.0
    )

    return {
        **base,
        "total_requests_decided": total_decisions,
        "auto_resolve_pct": auto_pct,
        "prevented_refund_amount": round(prevented_amount, 2),
        "human_agreement_pct": round((agreed / total_resolved) * 100, 1) if total_resolved else None,
        "decision_counts": decision_counts,
        "fraud_bands": fraud_bands,
        "step_latencies": step_latencies,
    }
