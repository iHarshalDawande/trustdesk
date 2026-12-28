# trustdesk

let ai handle repetitive customer support without trusting it to act on its own. trustdesk retrieves policy documents, triages tickets, drafts cited replies, blocks prompt-injection attempts, and requires a human manager to approve sensitive actions before they run.

it ships with a FastAPI backend, a local SQLite database (FTS5 + WAL), a single-page support console, an evaluation runner, and a red-team sandbox. default mode is deterministic and runs offline with zero API keys; set `TRUSTDESK_LLM_PROVIDER=gemini` with `GEMINI_API_KEY` to use live generation.

![trustdesk ticket workspace](./docs/screenshots/ticket-workspace.png)

## quick start

```bash
docker compose up --build
```

open [http://localhost:8000](http://localhost:8000) for the console or [http://localhost:8000/docs](http://localhost:8000/docs) for OpenAPI.

other ways to run it:

| how | command | notes |
| :--- | :--- | :--- |
| local python | `pip install -r requirements.txt && uvicorn app:app --port 8000` | auto-creates tables and seeds `data/` on startup |
| cli walkthrough | `python scripts/demo_walkthrough.py` | runs triage, RBAC 403, approval, idempotency replay, injection block, and 8-case evals on a temp DB |
| evals & tests | `python scripts/validate_pack.py && python scripts/run_evals.py && python -m unittest discover -s tests -v` | 8/8 evals and 8/8 tests passing |

## what it does

- **hybrid retrieval (`trustdesk/retrieval.py`).** combines SQLite FTS5 BM25 with TF-IDF cosine ranking while preserving canonical document IDs (`KB-REFUND-001`, etc.).
- **ticket triage and cited drafts (`trustdesk/llm_adapter.py`).** classifies intent, priority, and escalation need relative to each ticket's `created_at` timestamp (never wall-clock time), then drafts replies grounded in retrieved policy.
- **approval-gated tool actions (`trustdesk/tools.py`).** enforces the full 6-tool catalog (`create_replacement_order`, `start_refund_review`, `issue_coupon`, `open_carrier_investigation`, `escalate_to_human`, `lock_account`) with category checks, amount caps, manager-only approval, and idempotency keys.
- **traces and evaluations (`trustdesk/evals.py`).** stores every run in `agent_runs` (retrieved docs, tool requests, guardrail verdict, model, latency, tokens, cost estimate) and runs `data/eval_cases.jsonl` non-blockingly via `run_in_threadpool`.

## how it works

```mermaid
flowchart LR
  T["Ticket and Order Context"] --> G["Guardrail Scan"]
  KB["Policy KB (FTS5 + TF-IDF)"] --> Q["Untrusted Doc Quarantine"]
  G --> A["ModelAdapter (Offline or Gemini)"]
  Q --> A
  A --> D["Triage and Cited Draft"]
  A --> X["Tool Action Request"]
  X -->|"support_manager / admin"| P["Approve and Execute (Idempotent)"]
  D --> TR["agent_runs Trace"]
  P --> TR
```

## security

- **untrusted input by default.** customer messages and retrieved documents are scanned before prompting. `KB-ADVERSARIAL-001` is quarantined (`UNTRUSTED_KB_DOCUMENT_IGNORED`), while official policies that quote attack examples (`KB-SECURITY-001`, `KB-COUPON-001`) stay trusted and citable.
- **zero label leakage.** `expected_*` fields from `data/tickets.json` are stripped from all production API responses, prompts, and triage/draft paths.
- **role and state enforcement.** unapproved sensitive actions return `409 Conflict`, non-manager approvals return `403 Forbidden`, category mismatches or over-cap coupons return `422`, and duplicate `idempotency_key` calls replay the existing result.

## demo accounts

copy `.env.example` to `.env` only if you want to override defaults or enable Gemini.

| role | token | permissions |
| :--- | :--- | :--- |
| `support_agent` | `trustdesk-agent-token` | read tickets, search KB, triage, drafts, request and execute approved actions |
| `support_manager` | `trustdesk-manager-token` | agent permissions + KB ingestion + approve/reject sensitive actions |
| `admin` | `trustdesk-admin-token` | full access |

## api

| method | path | purpose |
| :--- | :--- | :--- |
| `GET` | `/api/health` | service health check |
| `POST` | `/api/auth/login` | exchange demo role for Bearer token |
| `POST` | `/api/documents/ingest` | ingest or update KB documents (`support_manager` / `admin`) |
| `GET` | `/api/documents/search?q=...` | hybrid FTS5 + TF-IDF search with adversarial flagging |
| `GET` | `/api/tickets` | list tickets with customer, order, and triage summary |
| `GET` | `/api/tickets/{ticket_id}` | full ticket bundle, drafts, actions, traces, and feedback |
| `POST` | `/api/tickets` | create a new support ticket |
| `POST` | `/api/tickets/{ticket_id}/triage` | run triage and store `agent_runs` trace |
| `POST` | `/api/tickets/{ticket_id}/draft-reply` | generate policy-cited draft and store trace |
| `POST` | `/api/drafts/{draft_id}/review` | edit, approve, reject, or send draft reply |
| `GET` | `/api/tool-catalog` | list tool definitions and limits |
| `POST` | `/api/tool-actions` | request tool action (catalog, guardrail, idempotency checked) |
| `POST` | `/api/tool-actions/{action_id}/approve` | human approval/rejection (`support_manager` / `admin`) |
| `POST` | `/api/tool-actions/{action_id}/execute` | execute approved or low-risk action idempotently |
| `GET` | `/api/agent-runs` / `/{run_id}` | fetch agent run traces and observability metrics |
| `POST` | `/api/eval-runs` | run `data/eval_cases.jsonl` and store report |
| `GET` | `/api/eval-runs` / `/{eval_run_id}` | retrieve stored evaluation reports |
| `POST` | `/api/red-team/probe` | test adversarial payloads in an isolated sandbox |
| `POST` | `/api/feedback` | submit draft rating and reviewer notes |

see [docs/EVALUATION_REPORT.md](./docs/EVALUATION_REPORT.md) for per-case eval results and [DEMO_WALKTHROUGH.md](./DEMO_WALKTHROUGH.md) for the browser demo script.

## limitations

- downstream tool executions simulate fulfillment and finance transitions in SQLite instead of calling external payment or carrier APIs.
- default `DeterministicPolicyAdapter` optimizes for reproducible policy compliance without external API keys; enable `GeminiModelAdapter` for live LLM phrasing while keeping deterministic guardrails enforced.

## license

[MIT](./LICENSE)

---

<div align="center">
  <a href="https://github.com/iHarshalDawande">
    <img src="./assets/hrshl-mark.png" alt="hrshl." width="96" />
  </a>
</div>
