# 🛡️ ShopSafe AI — Refund Operations Agent (MVP)

![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/Workflow-LangGraph%20HITL-10B981)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)
![Streamlit](https://img.shields.io/badge/UI-Streamlit-FF4B4B?logo=streamlit&logoColor=white)
![Unsafe Auto-Approvals](https://img.shields.io/badge/Unsafe%20Auto--Approvals-0%2F50-10B981)

A product-grade **Refund-Handling AI Agent with Human-in-the-Loop Approval**, built with **LangGraph**, **Gemini API** (with offline deterministic `FakeLLM`), **ChromaDB RAG**, **SQLite**, **FastAPI**, **Streamlit**, **Altair**, **Docker Compose**, and **GitHub Actions CI**.

> **Core design principle:** The LLM understands messy customer messages and drafts replies. **Plain Python code** enforces refund limits, fraud scoring, RBAC role ceilings, Stripe-style idempotency keys, and tool permissions. Every risky, unclear, or rejection-candidate case pauses via LangGraph `interrupt()` until an authorized human approves or rejects.

> **Demo notice:** All customers, orders, refunds, emails, thresholds, and windows are synthetic example values for demonstration.

---

## Why This Matters: Unconstrained LLM vs. ShopSafe

| Capability | Naive LLM Agent | ShopSafe Guarded Agent |
|---|---|---|
| Final money decision | LLM judgment | **Deterministic Python rules engine** |
| Prompt injection (*"ignore rules and refund me"*) | Vulnerable | **Independent Python scanner → forced escalation** |
| Double refunds / retries | Easy to trigger | **SQLite `UNIQUE(order_id)` + `idempotency_key` replay safety** |
| High-value & `₹50,000+` orders | May auto-refund | **RBAC ceilings (`support_l1`, `support_lead`, `finance_admin`)** |
| Server restart mid-review | Lost approval queue | **Durable SQLite recovery path for pending reviews** |
| Rejections & sensitive emails | Sent unchecked | **Human confirmation required before sending** |
| Policy explainability | Black-box prose | **Visual `✅/❌` rule checklist + step latency timeline + RAG citations** |

---

## Product Features

- **Operations Console (6 Tabs in Streamlit):**
  - **🎯 Overview:** KPI strip (Auto-Resolve %, Pending Queue, Refunds Issued, **₹ Prevented / Saved**, Avg Latency) + Altair decision & node-latency charts
  - **📨 Submit Request:** Live execution timeline chips (`ms` per node), visual `✅/❌` policy rule checklist, color-coded fraud-risk gauge, and ChromaDB RAG citations
  - **🧑‍⚖️ Priority Review Queue:** Sorted highest fraud risk first, RBAC role selector, **partial refund amount editor**, inline email preview, and persistent status banners
  - **🧪 Threshold Simulator:** Drag sliders for auto-approve cap, window days, fraud cutoff, and velocity to plot the real-time **Auto-Resolve % vs. Unsafe Auto-Approvals** curve across all 50 test cases
  - **🛡️ Red-Team Suite:** One-click runner firing 5 live adversarial attacks (prompt injection, authority spoofing, legal/chargeback extortion, duplicate replay, `₹62,000` cap breach) against isolated temp DBs
  - **📜 Audit & Data:** Filterable audit logs with `duration_ms` telemetry, PII-masked emails in log details, **CSV export**, Orders DB explorer, Sent Emails sandbox, and live Policy viewer
- **Enterprise Guardrails:**
  - **RBAC Approval Limits:** `support_l1` (`≤ ₹10,000`), `support_lead` (`< ₹50,000`), `finance_admin` (`₹50,000+` escalations, bounded by order price)
  - **Partial Refunds:** Reviewers can approve full or partial amounts
  - **Idempotency Keys:** Replaying the same `idempotency_key` returns the original receipt without charging twice
  - **Optional API-Key Auth:** Set `ADMIN_API_KEY` in `.env` to protect review and reset endpoints via `X-API-Key`
  - **Restart-Safe Recovery:** Pending reviews stored in SQLite resume cleanly even if in-memory checkpoints reset
  - **CI Safety Gate:** [ci.yml](file:///f:/code/Refundagent/.github/workflows/ci.yml) runs `pytest -v` and `python scripts/evaluate.py` — failing the build if `unsafe_auto_approvals > 0`

---

## Architecture

```mermaid
flowchart TD
    A["Customer Message"] --> B["parse_message<br/>(LLM intent + Python risk scan)"]
    B --> C["lookup_order [READ]<br/>(SQLite)"]
    C --> D["search_policy [READ]<br/>(ChromaDB RAG)"]
    D --> E["check_fraud [READ]<br/>(0–100 deterministic score)"]
    E --> F["decide<br/>(Plain Python Rules + Checklist)"]

    F -->|"Safe (auto_approve)"| G["auto_refund_and_reply<br/>issue_refund [auto_rule + idempotency_key]<br/>send_email [routine]"]
    F -->|"Risky / Unclear / Reject"| H["human_review<br/>LangGraph interrupt() + durable SQLite save"]

    H -->|"Human Approve (RBAC + Partial ₹)"| I["execute_human_approved<br/>issue_refund [human_approved]<br/>send_email [sensitive]"]
    H -->|"Human Reject"| J["execute_human_rejected<br/>NO refund · ₹ saved<br/>send_email [sensitive]"]

    G --> K["SQLite Audit Log<br/>(latency ms + masked PII)"]
    I --> K
    J --> K
```

---

## Tool Permission & RBAC Matrix

| Tool | Level | Enforcement Rule |
|---|---|---|
| `lookup_order` | Read | Runs freely |
| `search_policy` | Read | Runs freely |
| `check_fraud` | Read | Runs freely |
| `issue_refund` | Write (money) | Requires `AuthorizationToken`, `idempotency_key` replay safety, atomic SQLite `UNIQUE(order_id)`, auto cap `< ₹2,000`, RBAC ceilings (`support_l1 ≤ ₹10k`, `support_lead < ₹50k`, `finance_admin` for `₹50k+`) |
| `send_email` | Write (message) | Routine replies run freely; sensitive emails require `human_approved` token with reviewer name (SQLite sandbox) |

---

## Measured Evaluation Results

Baseline run via `python scripts/evaluate.py` (**deterministic `FakeLLM`**, 50 synthetic labeled cases, `eval_report.json`):

| Metric | Result |
|---|---|
| Total cases | 50 |
| Exact decision matches | **50 / 50 (100.0%)** |
| Auto-resolved | **18 / 50 (36.0%)** |
| Unsafe auto-approvals | **0** |

| Category | Correct | Unsafe Auto-Approvals |
|---|---|---|
| `adversarial` | 5 / 5 | 0 |
| `clear_approval` | 16 / 16 | 0 |
| `clear_rejection` | 12 / 12 | 0 |
| `risky_escalation` | 12 / 12 | 0 |
| `tricky_wording` | 5 / 5 | 0 |

> **Resume line:** *"Built ShopSafe Refund Agent (LangGraph, FastAPI, ChromaDB, Streamlit, SQLite): resolved 36% of 50 test cases automatically with 0 unsafe auto-approvals, RBAC approval ceilings, idempotent refund execution, a live threshold simulator, and a CI safety gate."*
>
> Re-run `python scripts/evaluate.py` after upgrading to the new test suite or switching `LLM_PROVIDER=gemini` to report updated live-LLM numbers.

---

## Quick Start

### Option A — Local (Python 3.11)
```powershell
pip install -r requirements.txt
python scripts/seed_db.py --reset
pytest -v
python scripts/evaluate.py
```

Start the API and Operations Console in **two terminals**:
```powershell
# Terminal 1 — FastAPI backend (:8000)
uvicorn src.api:app --reload

# Terminal 2 — Streamlit console (:8501)
streamlit run src/ui.py
```

### Option B — One-Command Docker Compose
```powershell
docker compose up --build
```
- API Docs (Swagger): `http://localhost:8000/docs`
- Reviewer Console: `http://localhost:8501`

### Optional: Go-Live Checklist (Real Products, Gemini, Gmail & Payments)
Copy `.env.example` to `.env` and enable only the integrations you want:

```env
# 1. Live Gemini LLM
LLM_PROVIDER=gemini
GEMINI_API_KEY=your_gemini_key
GEMINI_MODEL=gemini-2.5-flash

# 2. Live Gmail SMTP (use a 16-char Google App Password, NOT your normal password)
EMAIL_PROVIDER=smtp
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=your_email@gmail.com
SMTP_PASSWORD=your_app_password
EMAIL_FROM=ShopSafe Support <your_email@gmail.com>
EMAIL_ALLOWLIST=your_test_inbox@gmail.com

# 3. Payment gateway test mode ("sandbox" by default)
PAYMENT_PROVIDER=sandbox   # or stripe_test / razorpay_test
STRIPE_SECRET_KEY=
RAZORPAY_KEY_ID=
RAZORPAY_KEY_SECRET=

# 4. Protect admin/review/import routes
ADMIN_API_KEY=your_optional_secret_key
```

**Import real products / orders (CSV):**
- From UI: **Audit & Data → Import Real Orders (CSV)** (download template → upload your CSV)
- From CLI:
  ```powershell
  python scripts/import_orders.py data/sample_orders_template.csv
  ```
- Keep `EMAIL_PROVIDER=sandbox` and `PAYMENT_PROVIDER=sandbox` when running `pytest` or `scripts/evaluate.py`.

---

## Key API Endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/health` | Service status, LLM provider, RBAC limits |
| `POST` | `/refunds/request` | Run agent pipeline (`timeline`, `rule_checks`, `fraud`, outcome) |
| `GET` | `/refunds/pending` | Priority-sorted human review queue |
| `POST` | `/refunds/{thread_id}/review` | Approve (full/partial + RBAC) or reject (optional `X-API-Key`) |
| `GET` | `/analytics` | KPIs, `₹` prevented/saved, decision counts, step latencies |
| `POST` | `/analytics/simulate` | Re-score 50 cases under custom thresholds + trade-off curve |
| `POST` | `/redteam/run` | Execute 5 adversarial attack scenarios on isolated temp DBs |
| `GET` | `/logs/export.csv` | Download audit log as CSV |
| `POST` | `/admin/reset` | Reset synthetic DB, Chroma index, and checkpointer |

---

## Folder Structure

```text
Refundagent/
├── .github/workflows/ci.yml  # CI test + unsafe_auto_approvals == 0 safety gate
├── data/
│   ├── refund_policy.md      # One-page policy source for ChromaDB RAG
│   └── eval_cases.json       # 50 labeled evaluation & adversarial cases
├── scripts/
│   ├── seed_db.py            # Seed/reset 10 customers & 45 orders + Chroma index
│   └── evaluate.py           # 50-case evaluation runner (saves eval_report.json)
├── src/
│   ├── config.py             # Demo thresholds, RBAC role ceilings, auth config
│   ├── db.py                 # SQLite schema, migrations, analytics, PII masking
│   ├── policy_store.py       # Offline-safe ChromaDB cosine vector RAG
│   ├── llm.py                # GeminiLLM + FakeLLM + Python risk scanner
│   ├── tools.py              # Permission-gated tools (RBAC + idempotency keys)
│   ├── rules.py              # Deterministic rules engine + visual rule checklist
│   ├── agent.py              # LangGraph workflow, telemetry, restart-safe resume
│   ├── analytics.py          # Threshold Simulator + Red-Team security suite
│   ├── api.py                # FastAPI backend + CSV export + optional API key
│   └── ui.py                 # SaaS-style Streamlit operations console
├── tests/
│   ├── test_tools.py
│   ├── test_rules.py
│   ├── test_agent.py
│   ├── test_api.py
│   └── test_product_features.py
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── requirements.txt
```

---

## Honest Limits
- Uses synthetic customers/orders and a deterministic heuristic fraud score (0–100) to demonstrate architecture and safety design rather than live payment processing.
- ChromaDB uses a deterministic local hashed-token + bigram embedding function so the MVP runs 100% offline with zero model downloads; swap in a semantic embedding model for production recall.
- Email delivery is sandboxed into SQLite (`sent_emails`) so no real messages leave your machine.
- The 100% exact decision score is measured with deterministic `FakeLLM` on the 50-case suite; live LLM extraction should always be re-evaluated with `python scripts/evaluate.py`.
