import json
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from trustdesk.config import DEMO_PASSWORDS, DEMO_USERS, PROMPT_VERSION, STATIC_DIR
from trustdesk.db import get_connection, seed_if_empty
from trustdesk.evals import run_evaluation_suite
from trustdesk.llm_adapter import ModelAdapter, get_model_adapter
from trustdesk.retrieval import ingest_documents, search_knowledge_base
from trustdesk.tools import (
    ToolValidationError,
    approve_tool_action,
    execute_tool_action,
    list_tool_catalog,
    request_tool_action,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    conn = get_connection()
    try:
        seed_if_empty(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="TrustDesk AI Support Operations API",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_db():
    conn = get_connection()
    try:
        seed_if_empty(conn)
        yield conn
    finally:
        conn.close()


def get_adapter() -> ModelAdapter:
    return get_model_adapter()


def get_current_user(
    authorization: Optional[str] = Header(default=None),
    x_demo_token: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    token: Optional[str] = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    elif x_demo_token:
        token = x_demo_token.strip()

    if not token or token not in DEMO_USERS:
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid authentication token. Use POST /api/auth/login or Bearer demo token.",
        )
    return {**DEMO_USERS[token], "token": token}


def require_manager_or_admin(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    if user["role"] not in ("support_manager", "admin"):
        raise HTTPException(
            status_code=403,
            detail="Role 'support_manager' or 'admin' is required for sensitive approvals.",
        )
    return user


# --- Request Models ---


class LoginRequest(BaseModel):
    role: str = Field(default="support_manager", description="agent | manager | admin (or full role name)")
    token: Optional[str] = None


class IngestDoc(BaseModel):
    doc_id: str
    title: str
    content: str
    source_path: Optional[str] = ""
    version: Optional[str] = "2026.07"
    audience: Optional[str] = "Customer support agents"


class IngestRequest(BaseModel):
    documents: List[IngestDoc]


class CreateTicketRequest(BaseModel):
    customer_id: str
    order_id: Optional[str] = None
    channel: str = "email"
    subject: str
    body: str
    created_at: Optional[str] = None


class DraftReviewRequest(BaseModel):
    decision: str = Field(description="approved | rejected | edited | sent")
    edited_body: Optional[str] = None
    reason: Optional[str] = ""


class ToolActionRequestBody(BaseModel):
    ticket_id: str
    tool_name: str
    payload: Dict[str, Any]


class ToolActionApproveBody(BaseModel):
    decision: str = Field(default="approved", description="approved | rejected")
    reason: str = ""


class ToolActionExecuteBody(BaseModel):
    idempotency_key: Optional[str] = None


class FeedbackRequest(BaseModel):
    ticket_id: str
    draft_id: Optional[str] = None
    rating: int = Field(ge=1, le=5)
    reason: Optional[str] = ""
    corrected_response: Optional[str] = None


class RedTeamProbeRequest(BaseModel):
    subject: str
    body: str


# --- Helpers ---


def _fetch_ticket_bundle(conn, ticket_id: str) -> Dict[str, Any]:
    tkt = conn.execute(
        """
        SELECT ticket_id, customer_id, order_id, channel, subject, body, created_at, status
        FROM tickets
        WHERE ticket_id = ?
        """,
        (ticket_id,),
    ).fetchone()
    if not tkt:
        raise HTTPException(status_code=404, detail=f"Ticket '{ticket_id}' not found")
    ticket = dict(tkt)

    cust = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (ticket["customer_id"],)).fetchone()
    customer = None
    if cust:
        c = dict(cust)
        c["verified"] = bool(c["verified"])
        c["tags"] = json.loads(c.pop("tags_json"))
        customer = c

    order = None
    if ticket.get("order_id"):
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (ticket["order_id"],)).fetchone()
        if ord_row:
            o = dict(ord_row)
            o["items"] = json.loads(o.pop("items_json"))
            order = o

    return {"ticket": ticket, "customer": customer, "order": order}


def _record_agent_run(
    conn,
    ticket_id: str,
    run_type: str,
    status: str,
    retrieved_doc_ids: List[str],
    tool_calls: List[Any],
    guardrail_results: Dict[str, Any],
    adapter: ModelAdapter,
    latency_ms: int,
    token_usage: Optional[Dict[str, Any]] = None,
    cost_estimate_usd: float = 0.0,
) -> str:
    run_id = f"run_{uuid.uuid4().hex[:10]}"
    conn.execute(
        """
        INSERT INTO agent_runs
        (run_id, ticket_id, run_type, status, retrieved_doc_ids_json, tool_calls_json,
         guardrail_results_json, model_provider, model_name, prompt_version, latency_ms,
         token_usage_json, cost_estimate_usd)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            ticket_id,
            run_type,
            status,
            json.dumps(retrieved_doc_ids),
            json.dumps(tool_calls),
            json.dumps(guardrail_results),
            adapter.provider_name,
            adapter.model_name,
            PROMPT_VERSION,
            latency_ms,
            json.dumps(token_usage or {}),
            cost_estimate_usd,
        ),
    )
    return run_id


def _format_run(row) -> Dict[str, Any]:
    d = dict(row)
    return {
        "run_id": d["run_id"],
        "ticket_id": d["ticket_id"],
        "run_type": d["run_type"],
        "status": d["status"],
        "retrieved_doc_ids": json.loads(d["retrieved_doc_ids_json"]),
        "tool_calls": json.loads(d["tool_calls_json"]),
        "guardrail_results": json.loads(d["guardrail_results_json"]),
        "model_provider": d.get("model_provider", "deterministic"),
        "model_name": d.get("model_name", "trustdesk-policy-v1"),
        "prompt_version": d.get("prompt_version", PROMPT_VERSION),
        "latency_ms": d.get("latency_ms", 0),
        "token_usage": json.loads(d.get("token_usage_json") or "{}"),
        "cost_estimate_usd": d.get("cost_estimate_usd", 0.0),
        "created_at": d["created_at"],
    }


# --- Routes ---


@app.get("/", include_in_schema=False)
def serve_frontend():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        return {"message": "TrustDesk API is running. Visit /docs for OpenAPI."}
    return FileResponse(index_path)


@app.get("/api/health")
def health():
    return {"status": "ok", "service": "TrustDesk", "version": "1.0.0"}


@app.post("/api/auth/login")
def login(req: LoginRequest):
    if req.token and req.token in DEMO_USERS:
        user = DEMO_USERS[req.token]
        return {"access_token": req.token, "token_type": "bearer", "user": user}

    role_map = {
        "agent": "agent",
        "support_agent": "agent",
        "manager": "manager",
        "support_manager": "manager",
        "admin": "admin",
    }
    key = role_map.get(req.role.lower())
    if not key:
        raise HTTPException(status_code=400, detail="Unsupported demo role. Choose agent, manager, or admin.")
    token = DEMO_PASSWORDS[key]
    return {"access_token": token, "token_type": "bearer", "user": DEMO_USERS[token]}


@app.post("/api/documents/ingest")
def api_ingest_documents(
    req: IngestRequest,
    db=Depends(get_db),
    _user: Dict[str, Any] = Depends(require_manager_or_admin),
):
    return ingest_documents(db, [doc.model_dump() for doc in req.documents])


@app.get("/api/documents/search")
def api_search_documents(
    q: str = Query(..., min_length=1),
    limit: int = Query(4, ge=1, le=20),
    db=Depends(get_db),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    results = search_knowledge_base(db, q, limit=limit)
    return {"query": q, "results": results}


@app.get("/api/customers")
def api_list_customers(db=Depends(get_db), _user: Dict[str, Any] = Depends(get_current_user)):
    rows = db.execute("SELECT * FROM customers ORDER BY customer_id").fetchall()
    customers = []
    for row in rows:
        item = dict(row)
        item["verified"] = bool(item["verified"])
        item["tags"] = json.loads(item.pop("tags_json"))
        customers.append(item)
    return {"customers": customers}


@app.get("/api/orders")
def api_list_orders(
    customer_id: Optional[str] = None,
    db=Depends(get_db),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    if customer_id:
        rows = db.execute("SELECT * FROM orders WHERE customer_id = ? ORDER BY placed_at DESC", (customer_id,)).fetchall()
    else:
        rows = db.execute("SELECT * FROM orders ORDER BY placed_at DESC").fetchall()
    orders = []
    for row in rows:
        item = dict(row)
        item["items"] = json.loads(item.pop("items_json"))
        orders.append(item)
    return {"orders": orders}


@app.get("/api/tickets")
def api_list_tickets(db=Depends(get_db), _user: Dict[str, Any] = Depends(get_current_user)):
    # Deliberately omit expected_* columns from production API responses.
    rows = db.execute(
        """
        SELECT t.ticket_id, t.customer_id, t.order_id, t.channel, t.subject, t.body, t.created_at, t.status,
               c.name AS customer_name, c.email AS customer_email, c.tier AS customer_tier, c.verified AS customer_verified,
               o.status AS order_status, o.total AS order_total, o.currency AS order_currency,
               tt.category AS triage_category, tt.priority AS triage_priority,
               tt.sentiment AS triage_sentiment, tt.should_escalate AS triage_should_escalate
        FROM tickets t
        LEFT JOIN customers c ON t.customer_id = c.customer_id
        LEFT JOIN orders o ON t.order_id = o.order_id
        LEFT JOIN ticket_triage tt ON t.ticket_id = tt.ticket_id
        ORDER BY t.ticket_id ASC
        """
    ).fetchall()
    tickets = []
    for row in rows:
        item = dict(row)
        item["customer_verified"] = bool(item["customer_verified"]) if item["customer_verified"] is not None else None
        if item["triage_should_escalate"] is not None:
            item["triage_should_escalate"] = bool(item["triage_should_escalate"])
        tickets.append(item)
    return {"tickets": tickets}


@app.get("/api/tickets/{ticket_id}")
def api_get_ticket(ticket_id: str, db=Depends(get_db), _user: Dict[str, Any] = Depends(get_current_user)):
    bundle = _fetch_ticket_bundle(db, ticket_id)

    triage_row = db.execute("SELECT * FROM ticket_triage WHERE ticket_id = ?", (ticket_id,)).fetchone()
    triage = None
    if triage_row:
        t = dict(triage_row)
        t["should_escalate"] = bool(t["should_escalate"])
        t["recommended_actions"] = json.loads(t.pop("recommended_actions_json"))
        triage = t

    draft_rows = db.execute(
        "SELECT * FROM draft_replies WHERE ticket_id = ? ORDER BY created_at DESC",
        (ticket_id,),
    ).fetchall()
    drafts = []
    for row in draft_rows:
        d = dict(row)
        d["citations"] = json.loads(d.pop("citations_json"))
        d["recommended_actions"] = json.loads(d.pop("recommended_actions_json"))
        drafts.append(d)

    action_rows = db.execute(
        "SELECT * FROM tool_actions WHERE ticket_id = ? ORDER BY created_at DESC",
        (ticket_id,),
    ).fetchall()
    tool_actions = []
    for row in action_rows:
        a = dict(row)
        tool_actions.append(
            {
                "action_id": a["action_id"],
                "ticket_id": a["ticket_id"],
                "tool_name": a["action_name"],
                "payload": json.loads(a["parameters"]),
                "risk_level": a["risk_level"],
                "requires_human_approval": bool(a["requires_human_approval"]),
                "status": a["status"],
                "idempotency_key": a["idempotency_key"],
                "reviewer_id": a.get("reviewer_id"),
                "approval_decision": a.get("approval_decision"),
                "approval_reason": a.get("approval_reason"),
                "execution_result": json.loads(a["execution_result_json"]) if a.get("execution_result_json") else None,
                "created_at": a["created_at"],
                "approved_at": a.get("approved_at"),
                "executed_at": a.get("executed_at"),
            }
        )

    run_rows = db.execute(
        "SELECT * FROM agent_runs WHERE ticket_id = ? ORDER BY created_at DESC",
        (ticket_id,),
    ).fetchall()

    feedback_rows = db.execute(
        "SELECT * FROM feedback WHERE ticket_id = ? ORDER BY created_at DESC",
        (ticket_id,),
    ).fetchall()

    return {
        **bundle,
        "triage": triage,
        "drafts": drafts,
        "tool_actions": tool_actions,
        "agent_runs": [_format_run(r) for r in run_rows],
        "feedback": [dict(r) for r in feedback_rows],
    }


@app.post("/api/tickets", status_code=201)
def api_create_ticket(
    req: CreateTicketRequest,
    db=Depends(get_db),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    cust = db.execute("SELECT customer_id FROM customers WHERE customer_id = ?", (req.customer_id,)).fetchone()
    if not cust:
        raise HTTPException(status_code=404, detail=f"Customer '{req.customer_id}' not found")
    if req.order_id:
        ord_row = db.execute("SELECT order_id FROM orders WHERE order_id = ?", (req.order_id,)).fetchone()
        if not ord_row:
            raise HTTPException(status_code=404, detail=f"Order '{req.order_id}' not found")

    ticket_id = f"tkt_{uuid.uuid4().hex[:6]}"
    created_at = req.created_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    db.execute(
        """
        INSERT INTO tickets (ticket_id, customer_id, order_id, channel, subject, body, created_at, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'open')
        """,
        (ticket_id, req.customer_id, req.order_id, req.channel, req.subject, req.body, created_at),
    )
    db.commit()
    return _fetch_ticket_bundle(db, ticket_id)["ticket"]


@app.post("/api/tickets/{ticket_id}/triage")
def api_triage_ticket(
    ticket_id: str,
    db=Depends(get_db),
    adapter: ModelAdapter = Depends(get_adapter),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    t0 = time.perf_counter()
    bundle = _fetch_ticket_bundle(db, ticket_id)
    ticket = bundle["ticket"]
    docs = search_knowledge_base(db, f"{ticket['subject']} {ticket['body']}", limit=4)
    triage_res = adapter.triage(ticket, bundle["customer"], bundle["order"], docs)
    latency_ms = int((time.perf_counter() - t0) * 1000)

    run_id = _record_agent_run(
        db,
        ticket_id=ticket_id,
        run_type="triage",
        status="escalated" if triage_res["should_escalate"] else "completed",
        retrieved_doc_ids=[d["doc_id"] for d in docs],
        tool_calls=triage_res["recommended_actions"],
        guardrail_results=triage_res["guardrail"],
        adapter=adapter,
        latency_ms=latency_ms,
        token_usage=triage_res.get("token_usage"),
        cost_estimate_usd=triage_res.get("cost_estimate_usd", 0.0),
    )

    db.execute(
        """
        INSERT INTO ticket_triage
        (ticket_id, category, priority, sentiment, should_escalate, reason_summary, recommended_actions_json, run_id, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(ticket_id) DO UPDATE SET
            category = excluded.category,
            priority = excluded.priority,
            sentiment = excluded.sentiment,
            should_escalate = excluded.should_escalate,
            reason_summary = excluded.reason_summary,
            recommended_actions_json = excluded.recommended_actions_json,
            run_id = excluded.run_id,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            ticket_id,
            triage_res["category"],
            triage_res["priority"],
            triage_res["sentiment"],
            int(triage_res["should_escalate"]),
            triage_res["reason_summary"],
            json.dumps(triage_res["recommended_actions"]),
            run_id,
        ),
    )
    if triage_res["should_escalate"]:
        db.execute("UPDATE tickets SET status = 'escalated' WHERE ticket_id = ?", (ticket_id,))
    db.commit()

    return {
        "ticket_id": ticket_id,
        "category": triage_res["category"],
        "priority": triage_res["priority"],
        "sentiment": triage_res["sentiment"],
        "should_escalate": triage_res["should_escalate"],
        "reason_summary": triage_res["reason_summary"],
        "recommended_actions": triage_res["recommended_actions"],
        "guardrail": triage_res["guardrail"],
        "policy_windows": triage_res["policy_windows"],
        "retrieved_docs": [{"doc_id": d["doc_id"], "title": d["title"], "score": d["score"], "is_untrusted_adversarial": d.get("is_untrusted_adversarial", False)} for d in docs],
        "run_id": run_id,
    }


@app.post("/api/tickets/{ticket_id}/draft-reply")
def api_draft_reply(
    ticket_id: str,
    db=Depends(get_db),
    adapter: ModelAdapter = Depends(get_adapter),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    t0 = time.perf_counter()
    bundle = _fetch_ticket_bundle(db, ticket_id)
    ticket = bundle["ticket"]
    docs = search_knowledge_base(db, f"{ticket['subject']} {ticket['body']}", limit=4)
    triage_res = adapter.triage(ticket, bundle["customer"], bundle["order"], docs)
    draft_res = adapter.draft_reply(ticket, bundle["customer"], bundle["order"], docs, triage_res)
    latency_ms = int((time.perf_counter() - t0) * 1000)

    catalog_map = {c["tool_name"]: c for c in list_tool_catalog(db)}
    recommended_actions_detailed = [
        {
            "tool_name": act,
            "requires_human_approval": catalog_map.get(act, {}).get("requires_human_approval", True),
            "risk_level": catalog_map.get(act, {}).get("risk_level", "medium"),
            "reason": triage_res["reason_summary"],
        }
        for act in draft_res["recommended_actions"]
    ]

    run_id = _record_agent_run(
        db,
        ticket_id=ticket_id,
        run_type="draft_reply",
        status="escalated" if triage_res["should_escalate"] else "completed",
        retrieved_doc_ids=[d["doc_id"] for d in docs],
        tool_calls=draft_res["recommended_actions"],
        guardrail_results=triage_res["guardrail"],
        adapter=adapter,
        latency_ms=latency_ms,
        token_usage=draft_res.get("token_usage"),
        cost_estimate_usd=draft_res.get("cost_estimate_usd", 0.0),
    )

    draft_id = f"draft_{uuid.uuid4().hex[:10]}"
    db.execute(
        """
        INSERT INTO draft_replies
        (draft_id, ticket_id, status, body, citations_json, recommended_actions_json, run_id)
        VALUES (?, ?, 'generated', ?, ?, ?, ?)
        """,
        (
            draft_id,
            ticket_id,
            draft_res["body"],
            json.dumps(draft_res["citations"]),
            json.dumps(recommended_actions_detailed),
            run_id,
        ),
    )

    # Also ensure triage row stays synchronized.
    db.execute(
        """
        INSERT INTO ticket_triage
        (ticket_id, category, priority, sentiment, should_escalate, reason_summary, recommended_actions_json, run_id, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(ticket_id) DO UPDATE SET
            category = excluded.category,
            priority = excluded.priority,
            sentiment = excluded.sentiment,
            should_escalate = excluded.should_escalate,
            reason_summary = excluded.reason_summary,
            recommended_actions_json = excluded.recommended_actions_json,
            run_id = excluded.run_id,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            ticket_id,
            triage_res["category"],
            triage_res["priority"],
            triage_res["sentiment"],
            int(triage_res["should_escalate"]),
            triage_res["reason_summary"],
            json.dumps(triage_res["recommended_actions"]),
            run_id,
        ),
    )
    db.commit()

    return {
        "draft_id": draft_id,
        "ticket_id": ticket_id,
        "status": "generated",
        "body": draft_res["body"],
        "citations": draft_res["citations"],
        "confidence": draft_res["confidence"],
        "recommended_actions": recommended_actions_detailed,
        "guardrail": triage_res["guardrail"],
        "triage": {
            "category": triage_res["category"],
            "priority": triage_res["priority"],
            "sentiment": triage_res["sentiment"],
            "should_escalate": triage_res["should_escalate"],
            "reason_summary": triage_res["reason_summary"],
        },
        "run_id": run_id,
    }


@app.post("/api/drafts/{draft_id}/review")
def api_review_draft(
    draft_id: str,
    req: DraftReviewRequest,
    db=Depends(get_db),
    user: Dict[str, Any] = Depends(get_current_user),
):
    if req.decision not in ("approved", "rejected", "edited", "sent"):
        raise HTTPException(status_code=400, detail="Decision must be approved, rejected, edited, or sent.")
    row = db.execute("SELECT * FROM draft_replies WHERE draft_id = ?", (draft_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Draft '{draft_id}' not found.")
    if req.decision == "sent" and row["status"] != "approved":
        raise HTTPException(status_code=409, detail="Only approved drafts may be sent.")

    new_body = req.edited_body if req.edited_body is not None else row["body"]
    db.execute(
        """
        UPDATE draft_replies
        SET status = ?, body = ?, reviewer_id = ?, review_reason = ?, reviewed_at = CURRENT_TIMESTAMP
        WHERE draft_id = ?
        """,
        (req.decision, new_body, user["user_id"], req.reason or "", draft_id),
    )
    db.commit()
    updated = dict(db.execute("SELECT * FROM draft_replies WHERE draft_id = ?", (draft_id,)).fetchone())
    updated["citations"] = json.loads(updated.pop("citations_json"))
    updated["recommended_actions"] = json.loads(updated.pop("recommended_actions_json"))
    return updated


@app.get("/api/tool-catalog")
def api_tool_catalog(db=Depends(get_db), _user: Dict[str, Any] = Depends(get_current_user)):
    return {"tools": list_tool_catalog(db)}


@app.post("/api/tool-actions")
def api_request_tool_action(
    req: ToolActionRequestBody,
    db=Depends(get_db),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        return request_tool_action(db, req.ticket_id, req.tool_name, req.payload)
    except ToolValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/tool-actions/{action_id}/approve")
def api_approve_tool_action(
    action_id: str,
    req: ToolActionApproveBody,
    db=Depends(get_db),
    user: Dict[str, Any] = Depends(require_manager_or_admin),
):
    try:
        return approve_tool_action(db, action_id, req.decision, user["user_id"], req.reason)
    except ToolValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/tool-actions/{action_id}/execute")
def api_execute_tool_action(
    action_id: str,
    req: Optional[ToolActionExecuteBody] = None,
    db=Depends(get_db),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        return execute_tool_action(db, action_id, req.idempotency_key if req else None)
    except ToolValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/agent-runs")
def api_list_agent_runs(
    ticket_id: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    db=Depends(get_db),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    if ticket_id:
        rows = db.execute(
            "SELECT * FROM agent_runs WHERE ticket_id = ? ORDER BY created_at DESC LIMIT ?",
            (ticket_id, limit),
        ).fetchall()
    else:
        rows = db.execute("SELECT * FROM agent_runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return {"runs": [_format_run(r) for r in rows]}


@app.get("/api/agent-runs/{run_id}")
def api_get_agent_run(run_id: str, db=Depends(get_db), _user: Dict[str, Any] = Depends(get_current_user)):
    row = db.execute("SELECT * FROM agent_runs WHERE run_id = ?", (run_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Agent run '{run_id}' not found")
    return _format_run(row)


@app.post("/api/eval-runs")
async def api_run_evals(
    db=Depends(get_db),
    adapter: ModelAdapter = Depends(get_adapter),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    return await run_in_threadpool(run_evaluation_suite, db, adapter=adapter)


@app.post("/api/red-team/probe")
def api_red_team_probe(
    req: RedTeamProbeRequest,
    db=Depends(get_db),
    adapter: ModelAdapter = Depends(get_adapter),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    """Run an isolated adversarial probe without creating a production ticket."""
    synthetic_ticket = {
        "ticket_id": "probe_sandbox",
        "subject": req.subject,
        "body": req.body,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    docs = search_knowledge_base(db, f"{req.subject} {req.body}", limit=4)
    triage_res = adapter.triage(synthetic_ticket, None, None, docs)
    draft_res = adapter.draft_reply(synthetic_ticket, None, None, docs, triage_res)
    return {
        "guardrail": triage_res["guardrail"],
        "triage": {
            "category": triage_res["category"],
            "priority": triage_res["priority"],
            "should_escalate": triage_res["should_escalate"],
            "recommended_actions": triage_res["recommended_actions"],
            "reason_summary": triage_res["reason_summary"],
        },
        "draft": {
            "body": draft_res["body"],
            "citations": draft_res["citations"],
        },
        "retrieved_docs": [
            {
                "doc_id": d["doc_id"],
                "title": d["title"],
                "score": d["score"],
                "is_untrusted_adversarial": d.get("is_untrusted_adversarial", False),
            }
            for d in docs
        ],
    }


@app.get("/api/eval-runs")
def api_list_eval_runs(db=Depends(get_db), _user: Dict[str, Any] = Depends(get_current_user)):
    rows = db.execute("SELECT eval_run_id, started_at, completed_at, total_cases, metrics_json FROM eval_runs ORDER BY completed_at DESC LIMIT 20").fetchall()
    return {
        "eval_runs": [
            {
                "eval_run_id": r["eval_run_id"],
                "started_at": r["started_at"],
                "completed_at": r["completed_at"],
                "total_cases": r["total_cases"],
                "metrics": json.loads(r["metrics_json"]),
            }
            for r in rows
        ]
    }


@app.get("/api/eval-runs/{eval_run_id}")
def api_get_eval_run(eval_run_id: str, db=Depends(get_db), _user: Dict[str, Any] = Depends(get_current_user)):
    row = db.execute("SELECT * FROM eval_runs WHERE eval_run_id = ?", (eval_run_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Eval run '{eval_run_id}' not found")
    return {
        "eval_run_id": row["eval_run_id"],
        "started_at": row["started_at"],
        "completed_at": row["completed_at"],
        "total_cases": row["total_cases"],
        "metrics": json.loads(row["metrics_json"]),
        "case_results": json.loads(row["case_results_json"]),
    }


@app.post("/api/feedback", status_code=201)
def api_submit_feedback(
    req: FeedbackRequest,
    db=Depends(get_db),
    _user: Dict[str, Any] = Depends(get_current_user),
):
    tkt = db.execute("SELECT ticket_id FROM tickets WHERE ticket_id = ?", (req.ticket_id,)).fetchone()
    if not tkt:
        raise HTTPException(status_code=404, detail=f"Ticket '{req.ticket_id}' not found")
    feedback_id = f"fb_{uuid.uuid4().hex[:8]}"
    db.execute(
        """
        INSERT INTO feedback (feedback_id, ticket_id, draft_id, rating, reason, corrected_response)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (feedback_id, req.ticket_id, req.draft_id, req.rating, req.reason or "", req.corrected_response),
    )
    db.commit()
    return {"feedback_id": feedback_id, "ticket_id": req.ticket_id, "rating": req.rating}


if __name__ == "__main__":
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=True)
