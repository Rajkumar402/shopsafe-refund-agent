"""Tests for real-world integrations (CSV import, SMTP email, payment gateway adapter).

All external SMTP/gateway calls are mocked so zero real emails or charges ever fire.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src import config
from src.api import create_app
from src.config import POLICY_FILE_PATH
from src.db import import_orders_csv, seed_db
from src.llm import FakeLLM
from src.payments import PaymentGatewayError, get_payment_gateway
from src.policy_store import index_policy
from src.tools import AuthorizationToken, PermissionDeniedError, issue_refund, lookup_order, send_email


@pytest.fixture()
def rw_env(tmp_path: Path):
    db_path = tmp_path / "rw.db"
    chroma_path = tmp_path / "chroma"
    seed_db(db_path, reset=True, reference_date=date(2026, 12, 19))
    index_policy(chroma_path=chroma_path, policy_path=POLICY_FILE_PATH)
    app = create_app(
        db_path=db_path,
        chroma_path=chroma_path,
        policy_path=POLICY_FILE_PATH,
        llm=FakeLLM(),
        reference_date=date(2026, 12, 19),
    )
    return db_path, TestClient(app)


def test_import_orders_csv_validates_and_upserts(rw_env):
    db_path, _ = rw_env
    csv_text = "\n".join([
        "order_id,customer_id,customer_name,customer_email,item_name,category,price,order_date,delivery_date,status",
        "A201,C20,Real Buyer,buyer@example.com,Smartwatch Strap,accessories,1299,2026-12-15,2026-12-18,delivered",
        "A202,C20,Real Buyer,not-an-email,Bad Email Item,home,500,2026-12-15,2026-12-18,delivered",
        "A203,C20,Real Buyer,buyer@example.com,Negative Price,home,-50,2026-12-15,2026-12-18,delivered",
    ])
    report = import_orders_csv(csv_text, db_path=db_path)
    assert report["imported"] == 1
    assert report["skipped"] == 2
    assert len(report["errors"]) == 2

    order = lookup_order("A201", db_path=db_path)
    assert order is not None
    assert order["item_name"] == "Smartwatch Strap"
    assert order["price"] == 1299.0


def test_orders_template_and_upload_endpoints(rw_env):
    _, client = rw_env
    tmpl = client.get("/orders/template.csv")
    assert tmpl.status_code == 200
    assert "order_id,customer_id" in tmpl.text

    res = client.post(
        "/orders/import",
        files={"file": ("orders.csv", tmpl.text.encode("utf-8"), "text/csv")},
    )
    assert res.status_code == 200
    assert res.json()["imported"] == 1
    assert res.json()["skipped"] == 0

    bad = client.post(
        "/orders/import",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert bad.status_code == 400


def test_smtp_email_uses_tls_and_enforces_allowlist(rw_env, monkeypatch: pytest.MonkeyPatch):
    db_path, _ = rw_env
    fake_smtp = MagicMock()
    monkeypatch.setattr(config, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(config, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(config, "SMTP_PASSWORD", "app-password")
    monkeypatch.setattr(config, "EMAIL_FROM", "ShopSafe <sender@example.com>")
    monkeypatch.setattr(config, "EMAIL_ALLOWLIST", frozenset({"allowed@example.com"}))
    monkeypatch.setattr("src.tools.smtplib.SMTP", lambda *a, **kw: fake_smtp)

    # Blocked when recipient is not in EMAIL_ALLOWLIST
    with pytest.raises(PermissionDeniedError):
        send_email(
            to_email="other@example.com",
            subject="Test",
            body="Blocked",
            sensitivity="routine",
            db_path=db_path,
        )

    # Allowed recipient calls TLS + login + send_message
    out = send_email(
        to_email="allowed@example.com",
        subject="Refund Approved",
        body="Done",
        sensitivity="routine",
        db_path=db_path,
    )
    assert out["status"] == "sent_smtp"
    assert out["provider"] == "smtp"
    smtp_ctx = fake_smtp.__enter__.return_value
    smtp_ctx.starttls.assert_called_once()
    smtp_ctx.login.assert_called_once_with("sender@example.com", "app-password")
    smtp_ctx.send_message.assert_called_once()


def test_payment_gateway_adapter_and_sandbox_txn(rw_env):
    db_path, _ = rw_env
    tok = AuthorizationToken(source="auto_rule", reviewer="rules_engine", reason="safe")
    res = issue_refund(
        order_id="A101",
        amount=1499.0,
        reason="Damaged",
        authorization=tok,
        idempotency_key="rw-idem-1",
        db_path=db_path,
    )
    assert res["gateway_provider"] == "sandbox"
    assert res["gateway_txn_id"].startswith("txn_sandbox_a101_")

    with pytest.raises(PaymentGatewayError):
        get_payment_gateway("stripe_test")
    with pytest.raises(PaymentGatewayError):
        get_payment_gateway("razorpay_test")
