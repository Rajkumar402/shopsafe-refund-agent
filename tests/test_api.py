"""FastAPI endpoint tests using TestClient and isolated temp storage."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import create_app
from src.config import POLICY_FILE_PATH
from src.llm import FakeLLM


@pytest.fixture()
def client(tmp_path: Path):
    app = create_app(
        db_path=tmp_path / "api.db",
        chroma_path=tmp_path / "chroma",
        policy_path=POLICY_FILE_PATH,
        llm=FakeLLM(),
        reference_date=date(2026, 12, 19),
    )
    return TestClient(app)


def test_health_and_orders(client: TestClient):
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    orders = client.get("/orders")
    assert orders.status_code == 200
    assert orders.json()["count"] == 45


def test_submit_auto_approve_and_duplicate_conflict(client: TestClient):
    r1 = client.post("/refunds/request", json={"message": "My headphones arrived broken, order A101."})
    assert r1.status_code == 200
    assert r1.json()["status"] == "auto_approved"

    # Asking again triggers duplicate rejection review (never double-refunds!)
    r2 = client.post("/refunds/request", json={"message": "Please refund order A101 again."})
    assert r2.status_code == 200
    assert r2.json()["status"] == "awaiting_human_review"
    assert r2.json()["recommended_decision"] == "reject"


def test_pending_review_approve_and_double_resume_409(client: TestClient):
    sub = client.post("/refunds/request", json={"message": "Order A120 headphones are defective."})
    assert sub.status_code == 200
    tid = sub.json()["thread_id"]
    assert sub.json()["status"] == "awaiting_human_review"

    pending = client.get("/refunds/pending").json()
    assert pending["count"] == 1
    assert pending["items"][0]["thread_id"] == tid

    rev = client.post(
        f"/refunds/{tid}/review",
        json={"decision": "approve", "reviewer": "ananya_ops", "note": "Verified invoice"},
    )
    assert rev.status_code == 200
    assert rev.json()["status"] == "approved_after_review"

    # Second resume returns 409 Conflict
    rev2 = client.post(
        f"/refunds/{tid}/review",
        json={"decision": "approve", "reviewer": "ananya_ops", "note": "Retry"},
    )
    assert rev2.status_code == 409
