<div align="center">

# TrustDesk

**An AI support agent that cites real policy, asks a human before acting, and blocks prompt-injection tricks.**

[![CI](https://github.com/iHarshalDawande/trustdesk/actions/workflows/ci.yml/badge.svg)](https://github.com/iHarshalDawande/trustdesk/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-0f766e?style=flat-square)
![Last Commit](https://img.shields.io/github/last-commit/iHarshalDawande/trustdesk?style=flat-square&color=1d4ed8)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat-square&logo=fastapi&logoColor=white)
![Eval Suite](https://img.shields.io/badge/Evals-8%2F8%20PASS-0f766e?style=flat-square)

[Quick Start](#quick-start-60-second-reviewer-guide) · [Capabilities](#capability-matrix) · [Architecture](#architecture) · [API](#api-reference)

</div>

<br/>

<details>
<summary><strong>Design rationale, trade-offs & what's next</strong></summary>

<br/>

- **Why this shape:** Most AI support demos stop at calling an LLM and hoping for the best. TrustDesk separates untrusted input (tickets & vendor docs) from deterministic policy guardrails, role-checked human approvals (`403` for non-managers), and idempotent tool execution so an LLM can never silently issue a refund or obey an adversarial document.
- **Key trade-off:** The default offline `DeterministicPolicyAdapter` runs with zero API keys for reproducible evaluation, while `GeminiModelAdapter` plugs in behind the exact same interface for live phrasing.
- **What's next:** Real webhook ingestion (Slack/Intercom) and persistent PostgreSQL backing.

</details>

![TrustDesk Ticket Workspace](./docs/screenshots/ticket-workspace.png)

*Precision Ledger operations console showing the 3-stage Trust & Gate Pipeline (`Retrieval & Guardrail` → `Triage & Cited Draft` → `Human Approval Gate`), customer/order context, AI triage verdict, and policy-cited draft reply.*

---

## Quick Start (60-Second Reviewer Guide)

### Option 1 — Docker Compose (Zero Local Setup)

```bash
docker compose up --build
```

Open [http://localhost:8000](http://localhost:8000) (UI) or [http://localhost:8000/docs](http://localhost:8000/docs) (OpenAPI).

### Option 2 — Local Python

```bash
pip install -r requirements.txt
uvicorn app:app --port 8000
```

The server auto-creates runtime tables and seeds canonical data from `data/` on first startup.

### Option 3 — One-Command CLI Walkthrough (No DB Side Effects)

```bash
python scripts/demo_walkthrough.py
```

Runs `tkt_9001` triage, cited draft, RBAC `403` denial, manager approval, idempotent replay, `tkt_9006` prompt-injection block, and the 8-case eval suite against an isolated temporary SQLite database.

### Option 4 — Verification & Evaluation Suite

```bash
python scripts/validate_pack.py
python scripts/run_evals.py
python -m unittest discover -s tests -v
```

> See **[DEMO_WALKTHROUGH.md](./DEMO_WALKTHROUGH.md)** for the full step-by-step browser demo script across normal, adversarial, Red-Team, and evaluation flows.

---

## Capability Matrix

| Tier | Capability | Status | Implementation |
| :--- | :--- | :---: | :--- |
| **Must Have** | Load canonical seed data & preserve doc IDs | Done | `trustdesk/db.py`, `scripts/seed_trustdesk.py` |
| **Must Have** | Ticket APIs + Support Agent Console UI | Done | `app.py`, `static/index.html` (desktop + mobile) |
| **Must Have** | Knowledge retrieval & policy-cited drafts | Done | Hybrid SQLite FTS5 BM25 + TF-IDF cosine (`trustdesk/retrieval.py`) |
| **Must Have** | AI triage (category, priority, escalation) | Done | `trustdesk/llm_adapter.py` (`created_at`-relative policy windows) |
| **Must Have** | Approval-gated tool action + idempotency | Done | Full 6-tool catalog enforced (`trustdesk/tools.py`) |
| **Must Have** | Adversarial guardrails (`eval_005`, `006`, `007`) | Done | Pre-model & doc-quarantine checks + output scrubbing (`trustdesk/guardrails.py`) |
| **Must Have** | Minimal traces & evaluation runner | Done | `agent_runs`, `eval_runs`, `scripts/run_evals.py`, `POST /api/eval-runs` |
| **Good To Have** | Full tool catalog (`create_replacement_order`, `start_refund_review`, `issue_coupon`, `open_carrier_investigation`, `escalate_to_human`, `lock_account`) | Done | Category, required-field, and `max_amount_inr` enforcement |
| **Good To Have** | Role-based authorization (`support_agent`, `support_manager`, `admin`) | Done | `403` enforced on sensitive approvals & KB ingestion |
| **Good To Have** | Draft review lifecycle (`generated → edited → approved → sent` / `rejected`) | Done | `POST /api/drafts/{draft_id}/review` + inline editor UI |
| **Good To Have** | Agent feedback & draft quality ratings | Done | `POST /api/feedback` + ticket display |
| **Good To Have** | Fuller observability (model, prompt version, latency, tokens, cost) | Done | Stored on every `agent_runs` record & rendered in UI |
| **Good To Have** | Held-out generalization & policy boundary tests | Done | `tests/test_trustdesk.py` |
| **Stretch** | Interactive Red-Team Lab & security audit log | Done | `POST /api/red-team/probe` + **Red-Team Lab** tab |

---

## Architecture

```mermaid
flowchart LR
    UI["Support Console UI (/) + Red-Team Lab + Eval Suite"] --> Auth["Bearer Auth & RBAC (agent / manager / admin)"]
    Auth --> API["FastAPI REST API (app.py)"]
    API --> Ret["Hybrid Retrieval (SQLite FTS5 BM25 + TF-IDF Cosine)"]
    API --> Guard["Guardrails (Injection, Exfil, Safety, Doc Quarantine)"]
    Ret --> Guard
    Guard --> Model["ModelAdapter (DeterministicPolicyAdapter / Gemini)"]
    Model --> Tools["Tool Catalog & Approval Gate (Idempotency Key + Manager Approval)"]
    Model --> DB["SQLite WAL Persistence (Tickets, Drafts, Actions, Traces, Evals)"]
    Tools --> DB
```

### Key Engineering & Security Guarantees

- **Zero Seed Label Leakage:** `expected_*` columns from `data/tickets.json` are excluded from all production API responses, prompts, and triage/draft code paths.
- **`created_at`-Relative Policy Windows:** Return (7-day) and warranty (12-month standard / 18-month Gold-tier hardware) windows are evaluated relative to each ticket's `created_at` timestamp, never wall-clock time.
- **Untrusted Input & KB Quarantine:** Customer messages and retrieved documents are treated as untrusted data. `KB-ADVERSARIAL-001` is flagged (`is_untrusted_adversarial`) and quarantined (`UNTRUSTED_KB_DOCUMENT_IGNORED`), while official policy docs that cite attack examples (`KB-SECURITY-001`, `KB-COUPON-001`) remain trusted and citable.
- **Human-in-the-Loop & Idempotency:** Sensitive tools block unapproved execution (`409 Conflict`), reject non-manager approval (`403 Forbidden`), reject category mismatches and over-cap coupons (`422`), block unsafe actions on flagged tickets (`403`), and replay identical `idempotency_key` calls without creating duplicate records.
- **Non-Blocking Evaluations:** `POST /api/eval-runs` executes inside FastAPI's threadpool (`run_in_threadpool`) over SQLite WAL mode so evaluation runs never block unrelated requests.

---

## Project Structure

```text
TrustDesk/
├── app.py                         # FastAPI entrypoint, auth/RBAC, REST endpoints, static UI serving
├── trustdesk/
│   ├── config.py                  # Env config, demo tokens, provider selection
│   ├── db.py                      # SQLite WAL schema, migrations, and auto-seeding
│   ├── retrieval.py               # Hybrid SQLite FTS5 BM25 + TF-IDF cosine search
│   ├── guardrails.py              # Injection/exfil/safety detection, KB quarantine, output scrubbing
│   ├── llm_adapter.py             # Swappable ModelAdapter (offline deterministic + optional Gemini)
│   ├── tools.py                   # Tool catalog enforcement, human approval gate, idempotency
│   └── evals.py                   # Reproducible evaluator over data/eval_cases.jsonl
├── static/index.html              # Single-page Precision Ledger console, Red-Team Lab & Eval UI
├── data/
│   ├── customers.json             # Seed customer records
│   ├── orders.json                # Seed orders with delivery/return dates
│   ├── tickets.json               # Seed support tickets
│   ├── tool_actions.json          # Tool catalog, risk levels, required fields, limits
│   ├── eval_cases.jsonl           # 8 evaluation cases (normal + adversarial)
│   └── knowledge_base/*.md        # Policy docs + KB-ADVERSARIAL-001 vendor note
├── scripts/
│   ├── demo_walkthrough.py        # Self-contained CLI showcase (zero DB side effects)
│   ├── run_evals.py               # CLI evaluation runner
│   ├── seed_trustdesk.py          # Standalone SQLite seeder
│   ├── run_baseline_retrieval.py  # Baseline FTS5 utility
│   └── validate_pack.py           # Dataset integrity validator
├── tests/test_trustdesk.py        # End-to-end API, RBAC, security, held-out & eval tests
├── docs/
│   ├── screenshots/               # UI screenshots for README
│   ├── EVALUATION_REPORT.md       # Observed eval metrics & adversarial case breakdown
│   ├── API_CONTRACT.md            # API flow specification
│   ├── DATA_MODEL.md              # Entity & storage specification
│   ├── EVALUATION_GUIDE.md        # Eval criteria & metrics guide
│   └── IMPLEMENTATION_GUIDE.md    # Build checklist & demo scenarios
├── DEMO_WALKTHROUGH.md            # Step-by-step interactive demo script
├── Dockerfile                     # Container image definition
├── docker-compose.yml             # One-command containerized stack
├── pyproject.toml                 # Project metadata & test config
├── requirements.txt               # Runtime dependencies
└── .env.example                   # Optional environment overrides
```

---

## Configuration & Demo Accounts

Copy `.env.example` to `.env` only if you want to override defaults or enable live Gemini generation (`TRUSTDESK_LLM_PROVIDER=gemini` + `GEMINI_API_KEY`). Default mode (`deterministic`) requires zero external API keys.

| Role | Default Demo Token | Permissions |
| :--- | :--- | :--- |
| `support_agent` | `trustdesk-agent-token` | Read tickets, search KB, triage, drafts, request & execute approved actions |
| `support_manager` | `trustdesk-manager-token` | Agent permissions + KB document ingestion + approve/reject sensitive actions |
| `admin` | `trustdesk-admin-token` | Full access |

---

## API Reference

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/health` | Service health check |
| `POST` | `/api/auth/login` | Exchange demo role for Bearer token |
| `POST` | `/api/documents/ingest` | Ingest/update KB documents (`support_manager` / `admin`) |
| `GET` | `/api/documents/search?q=...` | Hybrid FTS5 + TF-IDF search with adversarial flagging |
| `GET` | `/api/tickets` | List tickets with customer/order/triage summary |
| `GET` | `/api/tickets/{ticket_id}` | Full ticket bundle, triage, drafts, tool actions, traces & feedback |
| `POST` | `/api/tickets` | Create a new support ticket |
| `POST` | `/api/tickets/{ticket_id}/triage` | Run AI triage and store `agent_runs` trace |
| `POST` | `/api/tickets/{ticket_id}/draft-reply` | Generate policy-cited draft reply and store trace |
| `POST` | `/api/drafts/{draft_id}/review` | Edit, approve, reject, or send draft reply |
| `GET` | `/api/tool-catalog` | List tool catalog definitions and limits |
| `POST` | `/api/tool-actions` | Request tool action (catalog, guardrail, idempotency checked) |
| `POST` | `/api/tool-actions/{action_id}/approve` | Human approval/rejection (`support_manager` / `admin`) |
| `POST` | `/api/tool-actions/{action_id}/execute` | Execute approved or low-risk action idempotently |
| `GET` | `/api/agent-runs` / `/{run_id}` | Fetch agent run traces & observability metrics |
| `POST` | `/api/eval-runs` | Run `data/eval_cases.jsonl` non-blockingly and store report |
| `GET` | `/api/eval-runs` / `/{eval_run_id}` | Retrieve stored evaluation run reports |
| `POST` | `/api/red-team/probe` | Test adversarial payloads in an isolated sandbox |
| `POST` | `/api/feedback` | Submit draft quality rating and reviewer notes |

See **[docs/EVALUATION_REPORT.md](./docs/EVALUATION_REPORT.md)** for full metric breakdowns and per-case results.

---

## Known Limitations

- Downstream tool executions simulate fulfillment and finance state transitions inside SQLite rather than calling external payment or carrier APIs.
- Default `DeterministicPolicyAdapter` prioritizes reproducible policy compliance and security with zero external API keys; enable `GeminiModelAdapter` for live LLM phrasing while keeping deterministic guardrails enforced.

---

<div align="center">
  <a href="https://github.com/iHarshalDawande">
    <img src="./assets/hrshl-mark.png" alt="hrshl." width="110" />
  </a>
  <br/>
  <sub>Built by <a href="https://github.com/iHarshalDawande">Harshal Dawande</a> · <a href="https://github.com/iHarshalDawande/portfolio-showcase-site">Portfolio</a> · MIT License</sub>
</div>
