"""FastAPI backend for the Refund-Handling AI Agent."""

from __future__ import annotations

import csv
import io
from datetime import date
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src import config
from src.agent import RefundAgentRunner
from src.analytics import run_redteam_suite, simulate_thresholds
from src.config import (
    ADMIN_API_KEY,
    AUTO_REFUND_MAX_AMOUNT,
    AUTO_REFUND_WINDOW_DAYS,
    DEFAULT_CHROMA_PATH,
    DEFAULT_DB_PATH,
    FRAUD_LOW_MAX,
    MAX_RECENT_REFUNDS_FOR_AUTO,
    POLICY_FILE_PATH,
    REVIEWER_ROLE_LIMITS,
)
from src.db import (
    ORDER_CSV_COLUMNS,
    get_analytics,
    get_pending_review,
    get_stats,
    import_orders_csv,
    list_audit_logs,
    list_orders,
    list_pending_reviews,
    list_sent_emails,
    seed_db,
)
from src.llm import LLMClient, get_llm
from src.policy_store import index_policy


class RefundRequestBody(BaseModel):
    message: str = Field(..., min_length=3, max_length=2000, description="Customer refund message")


class ReviewDecisionBody(BaseModel):
    decision: Literal["approve", "reject"]
    reviewer: str = Field(..., min_length=2, max_length=100)
    reviewer_role: Literal["support_l1", "support_lead", "finance_admin"] = Field(
        default="support_lead"
    )
    note: str = Field(default="", max_length=1000)
    approved_amount: float | None = Field(
        default=None,
        gt=0,
        description="Optional partial refund amount (defaults to full order price).",
    )


class SimulateThresholdsBody(BaseModel):
    auto_refund_max_amount: float = Field(default=AUTO_REFUND_MAX_AMOUNT, ge=100, le=50000)
    auto_refund_window_days: int = Field(default=AUTO_REFUND_WINDOW_DAYS, ge=1, le=30)
    fraud_low_max: int = Field(default=FRAUD_LOW_MAX, ge=5, le=90)
    max_recent_refunds_for_auto: int = Field(default=MAX_RECENT_REFUNDS_FOR_AUTO, ge=1, le=10)


def _verify_admin_key(x_api_key: str | None = Header(default=None)) -> None:
    """Optional API-key gate. Inactive when ADMIN_API_KEY is unset (open local demo)."""
    if ADMIN_API_KEY and x_api_key != ADMIN_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header.")


def create_app(
    *,
    db_path: Path | str | None = None,
    chroma_path: Path | str | None = None,
    policy_path: Path | str | None = None,
    llm: LLMClient | None = None,
    reference_date: date | None = None,
) -> FastAPI:
    resolved_db = Path(db_path) if db_path else DEFAULT_DB_PATH
    resolved_chroma = Path(chroma_path) if chroma_path else DEFAULT_CHROMA_PATH
    resolved_policy = Path(policy_path) if policy_path else POLICY_FILE_PATH

    seed_db(resolved_db, reset=False, reference_date=reference_date)
    index_policy(chroma_path=resolved_chroma, policy_path=resolved_policy)

    runner = RefundAgentRunner(
        db_path=resolved_db,
        chroma_path=resolved_chroma,
        policy_path=resolved_policy,
        llm=llm or get_llm(),
        reference_date=reference_date,
    )

    api = FastAPI(
        title="Refund-Handling AI Agent API",
        version="1.0.0",
        description="Safe refund automation using LangGraph human-in-the-loop interrupts, ChromaDB RAG, and plain-code decision rules.",
    )
    api.state.runner = runner
    api.state.db_path = resolved_db
    api.state.chroma_path = resolved_chroma
    api.state.policy_path = resolved_policy

    @api.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "llm_provider": runner.llm.name,
            "email_provider": config.EMAIL_PROVIDER,
            "payment_provider": config.PAYMENT_PROVIDER,
            "db_path": str(resolved_db),
            "auth_enabled": bool(ADMIN_API_KEY),
            "reviewer_role_limits": REVIEWER_ROLE_LIMITS,
        }

    @api.get("/stats")
    def stats() -> dict[str, Any]:
        return get_stats(resolved_db)

    @api.get("/analytics")
    def analytics() -> dict[str, Any]:
        return get_analytics(resolved_db)

    @api.post("/analytics/simulate")
    def simulate(body: SimulateThresholdsBody) -> dict[str, Any]:
        return simulate_thresholds(
            auto_refund_max_amount=body.auto_refund_max_amount,
            auto_refund_window_days=body.auto_refund_window_days,
            fraud_low_max=body.fraud_low_max,
            max_recent_refunds_for_auto=body.max_recent_refunds_for_auto,
            policy_path=resolved_policy,
        )

    @api.post("/redteam/run")
    def redteam() -> dict[str, Any]:
        return run_redteam_suite(policy_path=resolved_policy)

    @api.post("/refunds/request")
    def submit_refund_request(body: RefundRequestBody) -> dict[str, Any]:
        return runner.submit_request(body.message)

    @api.get("/refunds/pending")
    def get_pending_queue(
        status: Literal["pending", "approved", "rejected", "blocked", "all"] = Query(default="pending")
    ) -> dict[str, Any]:
        items = list_pending_reviews(status=status, db_path=resolved_db)
        return {"count": len(items), "items": items}

    @api.get("/refunds/{thread_id}")
    def get_case(thread_id: str) -> dict[str, Any]:
        review = get_pending_review(thread_id, db_path=resolved_db)
        logs = list_audit_logs(thread_id=thread_id, db_path=resolved_db)
        if not review and not logs:
            raise HTTPException(status_code=404, detail=f"Case '{thread_id}' not found.")
        return {"thread_id": thread_id, "review": review, "logs": logs}

    @api.post("/refunds/{thread_id}/review", dependencies=[Depends(_verify_admin_key)])
    def review_case(thread_id: str, body: ReviewDecisionBody) -> dict[str, Any]:
        review = get_pending_review(thread_id, db_path=resolved_db)
        if not review:
            raise HTTPException(status_code=404, detail=f"Review '{thread_id}' not found.")
        if review["status"] != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"Review '{thread_id}' has already been resolved as '{review['status']}'.",
            )
        try:
            return runner.resume_review(
                thread_id,
                decision=body.decision,
                reviewer=body.reviewer,
                reviewer_role=body.reviewer_role,
                note=body.note,
                approved_amount=body.approved_amount,
            )
        except RuntimeError as exc:
            raise HTTPException(
                status_code=409,
                detail=str(exc),
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Could not resume workflow for '{thread_id}': {exc}",
            ) from exc

    @api.get("/orders")
    def get_orders() -> dict[str, Any]:
        rows = list_orders(db_path=resolved_db)
        return {"count": len(rows), "orders": rows}

    @api.get("/orders/template.csv")
    def get_orders_template_csv() -> StreamingResponse:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(ORDER_CSV_COLUMNS)
        writer.writerow([
            "A201", "C20", "Demo Buyer", "demo.buyer@example.com",
            "Smartwatch Strap", "accessories", "1299",
            "2026-12-15", "2026-12-18", "delivered",
        ])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=shopsafe_orders_template.csv"},
        )

    @api.post("/orders/import", dependencies=[Depends(_verify_admin_key)])
    async def upload_orders_csv(file: UploadFile = File(...)) -> dict[str, Any]:
        if not (file.filename or "").lower().endswith(".csv"):
            raise HTTPException(status_code=400, detail="Please upload a .csv file.")
        raw = await file.read()
        try:
            csv_text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=400, detail="CSV file must be UTF-8 encoded.") from exc
        report = import_orders_csv(csv_text, db_path=resolved_db)
        return report

    @api.get("/logs")
    def get_logs(
        limit: int = Query(default=200, ge=1, le=1000),
        thread_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        rows = list_audit_logs(limit=limit, thread_id=thread_id, db_path=resolved_db)
        return {"count": len(rows), "logs": rows}

    @api.get("/logs/export.csv")
    def export_logs_csv(limit: int = Query(default=1000, ge=1, le=5000)) -> StreamingResponse:
        rows = list_audit_logs(limit=limit, db_path=resolved_db)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["log_id", "created_at", "thread_id", "order_id", "step", "action", "decision", "actor", "duration_ms", "reason"])
        for r in rows:
            writer.writerow([
                r["log_id"],
                r["created_at"],
                r["thread_id"],
                r["order_id"] or "",
                r["step"],
                r["action"],
                r["decision"] or "",
                r["actor"],
                r["duration_ms"] if r["duration_ms"] is not None else "",
                r["reason"] or "",
            ])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=shopsafe_audit_logs.csv"},
        )

    @api.get("/emails")
    def get_emails(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        rows = list_sent_emails(limit=limit, db_path=resolved_db)
        return {"count": len(rows), "emails": rows}

    @api.get("/policy")
    def get_policy_text() -> dict[str, str]:
        return {"content": resolved_policy.read_text(encoding="utf-8")}

    @api.post("/admin/reset", dependencies=[Depends(_verify_admin_key)])
    def reset_demo_data() -> dict[str, str]:
        seed_db(resolved_db, reset=True, reference_date=reference_date)
        index_policy(chroma_path=resolved_chroma, policy_path=resolved_policy)
        runner.reset_checkpointer()
        return {"status": "reset_complete"}

    return api


app = create_app()
