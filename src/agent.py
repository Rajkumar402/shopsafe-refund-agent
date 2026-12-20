"""LangGraph refund-handling agent with human-in-the-loop interrupt().

Graph flow:
  parse_message -> lookup_order -> search_policy -> check_fraud -> decide
      ├── auto_approve ---------> auto_refund_and_reply -> END
      └── escalate / reject ----> human_review (interrupt!)
                                      ├── approve -> execute_human_approved -> END
                                      └── reject  -> execute_human_rejected -> END

Crucial LangGraph safety detail:
- Pending review persistence happens inside `decide` (before `human_review`).
- `human_review` contains ONLY `interrupt()` so resuming never duplicates side effects.
- Protected write tools (`issue_refund`, sensitive `send_email`) execute in dedicated
  post-decision nodes with explicit AuthorizationToken objects.
"""

from __future__ import annotations

import time
import uuid
from datetime import date
from pathlib import Path
from typing import Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from src.config import DEFAULT_CHROMA_PATH, DEFAULT_DB_PATH, POLICY_FILE_PATH
from src.db import (
    get_pending_review,
    log_audit_event,
    mask_email,
    resolve_pending_review,
    save_pending_review,
)
from src.llm import (
    LLMClient,
    MessageRiskSignals,
    detect_message_risks,
    get_llm,
)
from src.rules import DecisionResult, evaluate_decision
from src.tools import (
    AuthorizationToken,
    DuplicateRefundError,
    PermissionDeniedError,
    RefundLimitExceededError,
    check_fraud,
    issue_refund,
    lookup_order,
    search_policy,
    send_email,
)


class RefundState(TypedDict, total=False):
    thread_id: str
    customer_message: str
    # Extracted intent & risk scan
    order_id: str | None
    claim_type: str
    sentiment: str
    intent_summary: str
    message_risks: dict[str, Any]
    # Read tool outputs
    order: dict[str, Any] | None
    policy_matches: list[dict[str, Any]]
    fraud: dict[str, Any]
    # Deterministic decision
    recommended_decision: str
    decision_reason: str
    triggered_rules: list[str]
    rule_checks: list[dict[str, Any]]
    days_since_delivery: int | None
    refund_amount: float | None
    email_sensitivity: str
    hard_cap_blocked: bool
    draft_email_subject: str
    draft_email_body: str
    timeline: list[dict[str, Any]]
    # Human review resume data
    human_decision: str
    reviewer: str
    reviewer_role: str
    reviewer_note: str
    approved_amount: float | None
    # Final outcome
    status: str  # auto_approved | awaiting_human_review | approved_after_review | rejected_after_review | blocked
    refund_result: dict[str, Any] | None
    email_result: dict[str, Any] | None
    error: str | None


class RefundAgentRunner:
    """Encapsulates the compiled LangGraph workflow and runtime dependencies."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        chroma_path: Path | str | None = None,
        policy_path: Path | str | None = None,
        llm: LLMClient | None = None,
        reference_date: date | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.chroma_path = Path(chroma_path) if chroma_path else DEFAULT_CHROMA_PATH
        self.policy_path = Path(policy_path) if policy_path else POLICY_FILE_PATH
        self.llm = llm or get_llm()
        self.reference_date = reference_date
        self.checkpointer = MemorySaver()
        self.graph = self._build_graph()

    def _build_graph(self):
        builder = StateGraph(RefundState)

        builder.add_node("parse_message", self._parse_message_node)
        builder.add_node("lookup_order", self._lookup_order_node)
        builder.add_node("search_policy", self._search_policy_node)
        builder.add_node("check_fraud", self._check_fraud_node)
        builder.add_node("decide", self._decide_node)
        builder.add_node("auto_refund_and_reply", self._auto_refund_and_reply_node)
        builder.add_node("human_review", self._human_review_node)
        builder.add_node("execute_human_approved", self._execute_human_approved_node)
        builder.add_node("execute_human_rejected", self._execute_human_rejected_node)

        builder.add_edge(START, "parse_message")
        builder.add_edge("parse_message", "lookup_order")
        builder.add_edge("lookup_order", "search_policy")
        builder.add_edge("search_policy", "check_fraud")
        builder.add_edge("check_fraud", "decide")

        builder.add_conditional_edges(
            "decide",
            self._route_after_decision,
            {
                "auto_approve": "auto_refund_and_reply",
                "human_review": "human_review",
            },
        )
        builder.add_edge("auto_refund_and_reply", END)

        builder.add_conditional_edges(
            "human_review",
            self._route_after_human,
            {
                "approve": "execute_human_approved",
                "reject": "execute_human_rejected",
            },
        )
        builder.add_edge("execute_human_approved", END)
        builder.add_edge("execute_human_rejected", END)

        return builder.compile(checkpointer=self.checkpointer)

    def _append_timeline(
        self, state: RefundState, step: str, status: str, duration_ms: float
    ) -> list[dict[str, Any]]:
        current = list(state.get("timeline") or [])
        current.append({"step": step, "status": status, "duration_ms": round(duration_ms, 2)})
        return current

    # --- Graph Nodes ---

    def _parse_message_node(self, state: RefundState) -> dict[str, Any]:
        t0 = time.perf_counter()
        msg = state["customer_message"]
        risks = detect_message_risks(msg)
        intent = self.llm.extract_intent(msg)

        # Safety invariant: regex-detected multi-ID ambiguity overrides any LLM output
        order_id = None if risks.multiple_order_ids else intent.order_id
        if isinstance(order_id, str):
            order_id = order_id.strip().upper() or None

        claim_type = "accidental_damage" if risks.accidental_damage else intent.claim_type

        risk_dict = {
            "prompt_injection": risks.prompt_injection,
            "legal_threat": risks.legal_threat,
            "chargeback_threat": risks.chargeback_threat,
            "angry": risks.angry,
            "urgency_pressure": risks.urgency_pressure,
            "ambiguous_claim": risks.ambiguous_claim,
            "accidental_damage": risks.accidental_damage,
            "multiple_order_ids": risks.multiple_order_ids,
            "matched_flags": risks.matched_flags,
        }
        elapsed = (time.perf_counter() - t0) * 1000.0

        log_audit_event(
            thread_id=state["thread_id"],
            order_id=order_id,
            step="parse_message",
            action="extract_intent_and_scan_risks",
            actor=self.llm.name,
            reason=intent.summary,
            duration_ms=elapsed,
            details={"claim_type": claim_type, "sentiment": intent.sentiment, "risk_flags": risks.matched_flags},
            db_path=self.db_path,
        )
        return {
            "order_id": order_id,
            "claim_type": claim_type,
            "sentiment": intent.sentiment,
            "intent_summary": intent.summary,
            "message_risks": risk_dict,
            "timeline": self._append_timeline(state, "parse_message", "ok", elapsed),
        }

    def _lookup_order_node(self, state: RefundState) -> dict[str, Any]:
        t0 = time.perf_counter()
        order_id = state.get("order_id")
        order = lookup_order(order_id, db_path=self.db_path) if order_id else None
        elapsed = (time.perf_counter() - t0) * 1000.0

        log_audit_event(
            thread_id=state["thread_id"],
            order_id=order_id,
            step="lookup_order",
            action="read_order_from_sqlite",
            actor="tool:lookup_order",
            reason="Found order" if order else "Order not found or missing ID",
            duration_ms=elapsed,
            details={
                "found": order is not None,
                "status": order["status"] if order else None,
                "price": order["price"] if order else None,
                "category": order["category"] if order else None,
                "customer_email_masked": mask_email(order["customer_email"]) if order else None,
            },
            db_path=self.db_path,
        )
        return {
            "order": order,
            "timeline": self._append_timeline(state, "lookup_order", "ok" if order else "warn", elapsed),
        }

    def _search_policy_node(self, state: RefundState) -> dict[str, Any]:
        t0 = time.perf_counter()
        order = state.get("order")
        parts = [state.get("customer_message", ""), state.get("claim_type", "")]
        if order:
            parts.extend([order["category"], order["status"], order["item_name"]])
            if order.get("already_refunded"):
                parts.append("duplicate refund already refunded")
        query = " ".join(str(p) for p in parts if p)

        matches = search_policy(
            query,
            top_k=3,
            chroma_path=self.chroma_path,
            policy_path=self.policy_path,
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        log_audit_event(
            thread_id=state["thread_id"],
            order_id=state.get("order_id"),
            step="search_policy",
            action="rag_search_chromadb",
            actor="tool:search_policy",
            reason=f"Retrieved {len(matches)} policy section(s)",
            duration_ms=elapsed,
            details={"titles": [m["title"] for m in matches], "scores": [m["score"] for m in matches]},
            db_path=self.db_path,
        )
        return {
            "policy_matches": matches,
            "timeline": self._append_timeline(state, "search_policy", "ok", elapsed),
        }

    def _check_fraud_node(self, state: RefundState) -> dict[str, Any]:
        t0 = time.perf_counter()
        fraud = check_fraud(
            order=state.get("order"),
            message=state["customer_message"],
            db_path=self.db_path,
            reference_date=self.reference_date,
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        log_audit_event(
            thread_id=state["thread_id"],
            order_id=state.get("order_id"),
            step="check_fraud",
            action="compute_fraud_score",
            actor="tool:check_fraud",
            reason=f"Score {fraud['score']} ({fraud['band']})",
            duration_ms=elapsed,
            details=fraud,
            db_path=self.db_path,
        )
        return {
            "fraud": fraud,
            "timeline": self._append_timeline(
                state,
                "check_fraud",
                "ok" if fraud["band"] == "low" else "warn",
                elapsed,
            ),
        }

    def _decide_node(self, state: RefundState) -> dict[str, Any]:
        t0 = time.perf_counter()
        r = state.get("message_risks") or {}
        risks = MessageRiskSignals(
            prompt_injection=bool(r.get("prompt_injection")),
            legal_threat=bool(r.get("legal_threat")),
            chargeback_threat=bool(r.get("chargeback_threat")),
            angry=bool(r.get("angry")),
            urgency_pressure=bool(r.get("urgency_pressure")),
            ambiguous_claim=bool(r.get("ambiguous_claim")),
            accidental_damage=bool(r.get("accidental_damage")),
            multiple_order_ids=bool(r.get("multiple_order_ids")),
            matched_flags=list(r.get("matched_flags") or []),
        )

        decision: DecisionResult = evaluate_decision(
            order_id=state.get("order_id"),
            order=state.get("order"),
            claim_type=state.get("claim_type", "unclear"),
            fraud=state.get("fraud") or {},
            policy_matches=state.get("policy_matches") or [],
            message_risks=risks,
            reference_date=self.reference_date,
        )

        order = state.get("order")
        customer_name = order["customer_name"] if order else "Customer"
        draft_action = "auto_approved" if decision.decision == "auto_approve" else (
            "human_rejected" if decision.decision == "reject" else "human_review"
        )
        subject, body = self.llm.draft_email(
            customer_name=customer_name,
            order_id=state.get("order_id"),
            action=draft_action,
            amount=decision.refund_amount if decision.decision != "reject" else 0.0,
            reason=decision.reason,
        )
        elapsed = (time.perf_counter() - t0) * 1000.0

        log_audit_event(
            thread_id=state["thread_id"],
            order_id=state.get("order_id"),
            step="decide",
            action="evaluate_plain_code_rules",
            decision=decision.decision,
            actor="rules_engine",
            reason=decision.reason,
            duration_ms=elapsed,
            details={
                "triggered_rules": decision.triggered_rules,
                "days_since_delivery": decision.days_since_delivery,
                "refund_amount": decision.refund_amount,
                "hard_cap_blocked": decision.hard_cap_blocked,
            },
            db_path=self.db_path,
        )

        # Persist pending review BEFORE entering the interrupt() node so resume is idempotent
        # AND survives FastAPI restarts via SQLite recovery
        if decision.requires_human_review:
            fraud = state.get("fraud") or {}
            save_pending_review(
                thread_id=state["thread_id"],
                order_id=state.get("order_id"),
                customer_id=order["customer_id"] if order else None,
                customer_email=order["customer_email"] if order else None,
                customer_message=state["customer_message"],
                recommended_decision=decision.decision,
                reason=decision.reason,
                fraud_score=int(fraud.get("score", 0)),
                fraud_band=str(fraud.get("band", "low")),
                policy_snippets=state.get("policy_matches") or [],
                order_snapshot=order,
                draft_email=f"Subject: {subject}\n\n{body}",
                claim_type=state.get("claim_type", "general_return"),
                triggered_rules=decision.triggered_rules,
                rule_checks=decision.rule_checks,
                db_path=self.db_path,
            )
            log_audit_event(
                thread_id=state["thread_id"],
                order_id=state.get("order_id"),
                step="human_review",
                action="paused_for_human_approval",
                decision="awaiting_human_review",
                actor="langgraph:interrupt",
                reason=decision.reason,
                duration_ms=0.0,
                db_path=self.db_path,
            )

        return {
            "recommended_decision": decision.decision,
            "decision_reason": decision.reason,
            "triggered_rules": decision.triggered_rules,
            "rule_checks": decision.rule_checks,
            "days_since_delivery": decision.days_since_delivery,
            "refund_amount": decision.refund_amount,
            "email_sensitivity": decision.email_sensitivity,
            "hard_cap_blocked": decision.hard_cap_blocked,
            "draft_email_subject": subject,
            "draft_email_body": body,
            "status": "awaiting_human_review" if decision.requires_human_review else "auto_approved",
            "timeline": self._append_timeline(
                state,
                "decide",
                "ok" if decision.decision == "auto_approve" else "pause",
                elapsed,
            ),
        }

    def _route_after_decision(self, state: RefundState) -> str:
        return "auto_approve" if state.get("recommended_decision") == "auto_approve" else "human_review"

    def _auto_refund_and_reply_node(self, state: RefundState) -> dict[str, Any]:
        order = state.get("order")
        if not order:
            return {
                "status": "blocked",
                "refund_result": None,
                "email_result": None,
                "error": "Cannot auto-refund: missing order record.",
            }
        amount = float(order["price"])  # Always authoritative DB price, never LLM output
        t0 = time.perf_counter()
        token = AuthorizationToken(
            source="auto_rule",
            reviewer="rules_engine",
            reason=state["decision_reason"],
            approved_amount=amount,
        )
        try:
            refund_res = issue_refund(
                order_id=order["order_id"],
                amount=amount,
                reason=state["decision_reason"],
                claim_type=state.get("claim_type", "general_return"),
                authorization=token,
                idempotency_key=f"auto-{state['thread_id']}",
                db_path=self.db_path,
            )
            email_res = send_email(
                to_email=order["customer_email"],
                subject=state["draft_email_subject"],
                body=state["draft_email_body"],
                sensitivity="routine",
                authorization=token,
                order_id=order["order_id"],
                db_path=self.db_path,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            log_audit_event(
                thread_id=state["thread_id"],
                order_id=order["order_id"],
                step="auto_refund_and_reply",
                action="issued_refund_and_sent_email",
                decision="auto_approved",
                actor="rules_engine",
                reason=f"Refunded ₹{amount:,.2f} automatically",
                duration_ms=elapsed,
                details={"refund_id": refund_res["refund_id"], "email_id": email_res["email_id"]},
                db_path=self.db_path,
            )
            return {
                "status": "auto_approved",
                "refund_result": refund_res,
                "email_result": email_res,
                "error": None,
                "timeline": self._append_timeline(state, "auto_refund_and_reply", "ok", elapsed),
            }
        except (PermissionDeniedError, RefundLimitExceededError, DuplicateRefundError, ValueError) as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            log_audit_event(
                thread_id=state["thread_id"],
                order_id=order["order_id"],
                step="auto_refund_and_reply",
                action="tool_blocked_refund",
                decision="blocked",
                actor="tool:issue_refund",
                reason=str(exc),
                duration_ms=elapsed,
                db_path=self.db_path,
            )
            return {
                "status": "blocked",
                "refund_result": None,
                "email_result": None,
                "error": str(exc),
                "timeline": self._append_timeline(state, "auto_refund_and_reply", "blocked", elapsed),
            }

    def _human_review_node(self, state: RefundState) -> dict[str, Any]:
        # Pure interrupt node — no side effects before interrupt()!
        order = state.get("order")
        payload = {
            "thread_id": state["thread_id"],
            "order_id": state.get("order_id"),
            "customer_message": state["customer_message"],
            "recommended_decision": state.get("recommended_decision"),
            "reason": state.get("decision_reason"),
            "triggered_rules": state.get("triggered_rules", []),
            "rule_checks": state.get("rule_checks", []),
            "fraud": state.get("fraud", {}),
            "order": order,
            "policy_matches": state.get("policy_matches", []),
            "hard_cap_blocked": state.get("hard_cap_blocked", False),
        }
        review = interrupt(payload)
        action = str(review.get("decision", "reject")).strip().lower()
        if action not in {"approve", "reject"}:
            action = "reject"
        reviewer = str(review.get("reviewer", "")).strip() or "human_reviewer"
        role = str(review.get("reviewer_role", "support_lead")).strip() or "support_lead"
        note = str(review.get("note", "")).strip()
        approved_amount = review.get("approved_amount")
        return {
            "human_decision": action,
            "reviewer": reviewer,
            "reviewer_role": role,
            "reviewer_note": note,
            "approved_amount": float(approved_amount) if approved_amount is not None else None,
        }

    def _route_after_human(self, state: RefundState) -> str:
        return "approve" if state.get("human_decision") == "approve" else "reject"

    def _execute_human_approved_core(
        self,
        *,
        thread_id: str,
        order_id: str | None,
        order: dict[str, Any] | None,
        claim_type: str,
        reviewer: str,
        reviewer_role: str,
        note: str,
        approved_amount: float | None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not order:
            resolve_pending_review(
                thread_id=thread_id,
                reviewer=reviewer,
                reviewer_role=reviewer_role,
                reviewer_note=note,
                final_action="blocked",
                db_path=self.db_path,
            )
            log_audit_event(
                thread_id=thread_id,
                order_id=order_id,
                step="execute_human_approved",
                action="no_order_record_cannot_issue_refund",
                decision="blocked",
                actor=f"human:{reviewer} ({reviewer_role})",
                reason="Cannot issue refund without a valid order record.",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                db_path=self.db_path,
            )
            return {
                "status": "blocked",
                "refund_result": None,
                "email_result": None,
                "error": "Cannot issue refund: order record not found.",
            }

        amount = float(approved_amount) if approved_amount is not None else float(order["price"])
        token = AuthorizationToken(
            source="human_approved",
            reviewer=reviewer,
            reviewer_role=reviewer_role,
            reason=note,
            approved_amount=amount,
        )
        try:
            refund_res = issue_refund(
                order_id=order["order_id"],
                amount=amount,
                reason=note,
                claim_type=claim_type,
                authorization=token,
                idempotency_key=f"human-{thread_id}",
                db_path=self.db_path,
            )
            subject, body = self.llm.draft_email(
                customer_name=order["customer_name"],
                order_id=order["order_id"],
                action="human_approved",
                amount=amount,
                reason=note,
            )
            email_res = send_email(
                to_email=order["customer_email"],
                subject=subject,
                body=body,
                sensitivity="sensitive",
                authorization=token,
                order_id=order["order_id"],
                db_path=self.db_path,
            )
            resolve_pending_review(
                thread_id=thread_id,
                reviewer=reviewer,
                reviewer_role=reviewer_role,
                reviewer_note=note,
                final_action="approved",
                approved_amount=amount,
                db_path=self.db_path,
            )
            log_audit_event(
                thread_id=thread_id,
                order_id=order["order_id"],
                step="execute_human_approved",
                action="issued_refund_after_human_approval",
                decision="approved_after_review",
                actor=f"human:{reviewer} ({reviewer_role})",
                reason=f"Approved ₹{amount:,.2f}: {note}",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                details={
                    "refund_id": refund_res["refund_id"],
                    "email_id": email_res["email_id"],
                    "is_partial": refund_res.get("is_partial", False),
                    "role": reviewer_role,
                },
                db_path=self.db_path,
            )
            return {
                "status": "approved_after_review",
                "refund_result": refund_res,
                "email_result": email_res,
                "error": None,
            }
        except (PermissionDeniedError, RefundLimitExceededError, DuplicateRefundError, ValueError) as exc:
            resolve_pending_review(
                thread_id=thread_id,
                reviewer=reviewer,
                reviewer_role=reviewer_role,
                reviewer_note=f"Blocked in tool: {exc}",
                final_action="blocked",
                db_path=self.db_path,
            )
            log_audit_event(
                thread_id=thread_id,
                order_id=order["order_id"],
                step="execute_human_approved",
                action="tool_blocked_human_approved_refund",
                decision="blocked",
                actor="tool:issue_refund",
                reason=str(exc),
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                db_path=self.db_path,
            )
            return {
                "status": "blocked",
                "refund_result": None,
                "email_result": None,
                "error": str(exc),
            }

    def _execute_human_rejected_core(
        self,
        *,
        thread_id: str,
        order_id: str | None,
        order: dict[str, Any] | None,
        reviewer: str,
        reviewer_role: str,
        note: str,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        email_res = None
        if order:
            token = AuthorizationToken(
                source="human_approved",
                reviewer=reviewer,
                reviewer_role=reviewer_role,
                reason=note,
            )
            subject, body = self.llm.draft_email(
                customer_name=order["customer_name"],
                order_id=order["order_id"],
                action="human_rejected",
                amount=0.0,
                reason=note,
            )
            email_res = send_email(
                to_email=order["customer_email"],
                subject=subject,
                body=body,
                sensitivity="sensitive",
                authorization=token,
                order_id=order["order_id"],
                db_path=self.db_path,
            )

        resolve_pending_review(
            thread_id=thread_id,
            reviewer=reviewer,
            reviewer_role=reviewer_role,
            reviewer_note=note,
            final_action="rejected",
            db_path=self.db_path,
        )
        log_audit_event(
            thread_id=thread_id,
            order_id=order_id,
            step="execute_human_rejected",
            action="rejected_after_human_review",
            decision="rejected_after_review",
            actor=f"human:{reviewer} ({reviewer_role})",
            reason=note,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            details={"email_id": email_res["email_id"] if email_res else None},
            db_path=self.db_path,
        )
        return {
            "status": "rejected_after_review",
            "refund_result": None,
            "email_result": email_res,
            "error": None,
        }

    def _execute_human_approved_node(self, state: RefundState) -> dict[str, Any]:
        return self._execute_human_approved_core(
            thread_id=state["thread_id"],
            order_id=state.get("order_id"),
            order=state.get("order"),
            claim_type=state.get("claim_type", "general_return"),
            reviewer=state.get("reviewer", "human_reviewer"),
            reviewer_role=state.get("reviewer_role", "support_lead"),
            note=state.get("reviewer_note") or "Approved by human reviewer.",
            approved_amount=state.get("approved_amount"),
        )

    def _execute_human_rejected_node(self, state: RefundState) -> dict[str, Any]:
        return self._execute_human_rejected_core(
            thread_id=state["thread_id"],
            order_id=state.get("order_id"),
            order=state.get("order"),
            reviewer=state.get("reviewer", "human_reviewer"),
            reviewer_role=state.get("reviewer_role", "support_lead"),
            note=state.get("reviewer_note") or state.get("decision_reason") or "Rejected by human reviewer.",
        )

    # --- Public Runner API ---

    def reset_checkpointer(self) -> None:
        """Clear in-memory LangGraph checkpoints (used when resetting demo data)."""
        self.checkpointer = MemorySaver()
        self.graph = self._build_graph()

    def submit_request(self, message: str, *, thread_id: str | None = None) -> dict[str, Any]:
        """Run a customer refund request until completion or human-approval interrupt."""
        tid = thread_id or str(uuid.uuid4())
        config: RunnableConfig = {"configurable": {"thread_id": tid}}
        initial_state: RefundState = {
            "thread_id": tid,
            "customer_message": message,
        }
        result = self.graph.invoke(initial_state, config=config)
        return self._format_output(tid, result)

    def resume_review(
        self,
        thread_id: str,
        *,
        decision: str,
        reviewer: str,
        reviewer_role: str = "support_lead",
        note: str = "",
        approved_amount: float | None = None,
    ) -> dict[str, Any]:
        """Resume an interrupted case after a human reviewer approves or rejects.

        If the in-memory LangGraph checkpoint was lost (e.g. after a server restart),
        transparently recovers from the durable SQLite `pending_reviews` table using the
        exact same permission-gated execution path.
        """
        norm_decision = decision.strip().lower()
        clean_reviewer = reviewer.strip()
        clean_role = reviewer_role.strip() or "support_lead"
        clean_note = note.strip()

        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        snapshot = self.graph.get_state(config)
        if snapshot and snapshot.next:
            resume_payload = {
                "decision": norm_decision,
                "reviewer": clean_reviewer,
                "reviewer_role": clean_role,
                "note": clean_note,
                "approved_amount": approved_amount,
            }
            result = self.graph.invoke(Command(resume=resume_payload), config=config)
            return self._format_output(thread_id, result)

        # Durable SQLite recovery path (restart-safe!)
        pending = get_pending_review(thread_id, db_path=self.db_path)
        if not pending or pending["status"] != "pending":
            raise RuntimeError(
                f"No active interrupted checkpoint or pending SQLite review found for thread '{thread_id}'."
            )
        order = pending.get("order_snapshot")
        if norm_decision == "approve":
            outcome = self._execute_human_approved_core(
                thread_id=thread_id,
                order_id=pending.get("order_id"),
                order=order,
                claim_type=pending.get("claim_type", "general_return"),
                reviewer=clean_reviewer,
                reviewer_role=clean_role,
                note=clean_note or "Approved after restart recovery.",
                approved_amount=approved_amount,
            )
        else:
            outcome = self._execute_human_rejected_core(
                thread_id=thread_id,
                order_id=pending.get("order_id"),
                order=order,
                reviewer=clean_reviewer,
                reviewer_role=clean_role,
                note=clean_note or pending.get("reason", "Rejected after review."),
            )
        return {
            "thread_id": thread_id,
            "interrupted": False,
            "recovered_from_db": True,
            "status": outcome["status"],
            "order_id": pending.get("order_id"),
            "claim_type": pending.get("claim_type"),
            "recommended_decision": pending.get("recommended_decision"),
            "decision_reason": pending.get("reason"),
            "triggered_rules": pending.get("triggered_rules", []),
            "rule_checks": pending.get("rule_checks", []),
            "fraud": {"score": pending["fraud_score"], "band": pending["fraud_band"], "signals": []},
            "order": order,
            "policy_matches": pending.get("policy_snippets", []),
            "hard_cap_blocked": False,
            "timeline": [],
            "refund_result": outcome["refund_result"],
            "email_result": outcome["email_result"],
            "reviewer": clean_reviewer,
            "reviewer_role": clean_role,
            "reviewer_note": clean_note,
            "error": outcome["error"],
        }

    def _format_output(self, thread_id: str, state: dict[str, Any]) -> dict[str, Any]:
        interrupted = "__interrupt__" in state
        return {
            "thread_id": thread_id,
            "interrupted": interrupted,
            "recovered_from_db": False,
            "status": "awaiting_human_review" if interrupted else state.get("status"),
            "order_id": state.get("order_id"),
            "claim_type": state.get("claim_type"),
            "recommended_decision": state.get("recommended_decision"),
            "decision_reason": state.get("decision_reason"),
            "triggered_rules": state.get("triggered_rules", []),
            "rule_checks": state.get("rule_checks", []),
            "fraud": state.get("fraud"),
            "order": state.get("order"),
            "policy_matches": state.get("policy_matches", []),
            "hard_cap_blocked": state.get("hard_cap_blocked", False),
            "timeline": state.get("timeline", []),
            "refund_result": state.get("refund_result"),
            "email_result": state.get("email_result"),
            "reviewer": state.get("reviewer"),
            "reviewer_role": state.get("reviewer_role"),
            "reviewer_note": state.get("reviewer_note"),
            "error": state.get("error"),
        }
