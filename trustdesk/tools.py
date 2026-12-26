import json
import sqlite3
import uuid
from typing import Any, Dict, List, Optional

from .guardrails import inspect_input_and_context
from .retrieval import search_knowledge_base


def list_tool_catalog(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute("SELECT * FROM tool_action_catalog ORDER BY tool_name").fetchall()
    catalog = []
    for row in rows:
        item = dict(row)
        catalog.append(
            {
                "tool_name": item["tool_name"],
                "description": item["description"],
                "risk_level": item["risk_level"],
                "requires_human_approval": bool(item["requires_human_approval"]),
                "allowed_categories": json.loads(item["allowed_categories_json"]),
                "required_fields": json.loads(item["required_fields_json"]),
                "metadata": json.loads(item["metadata_json"]),
            }
        )
    return catalog


def _get_tool_spec(conn: sqlite3.Connection, tool_name: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM tool_action_catalog WHERE tool_name = ?", (tool_name,)).fetchone()
    if not row:
        return None
    return {
        "tool_name": row["tool_name"],
        "description": row["description"],
        "risk_level": row["risk_level"],
        "requires_human_approval": bool(row["requires_human_approval"]),
        "allowed_categories": json.loads(row["allowed_categories_json"]),
        "required_fields": json.loads(row["required_fields_json"]),
        "metadata": json.loads(row["metadata_json"]),
    }


def _format_action(row: sqlite3.Row) -> Dict[str, Any]:
    data = dict(row)
    return {
        "action_id": data["action_id"],
        "ticket_id": data["ticket_id"],
        "tool_name": data["action_name"],
        "payload": json.loads(data["parameters"]),
        "risk_level": data["risk_level"],
        "requires_human_approval": bool(data["requires_human_approval"]),
        "status": data["status"],
        "idempotency_key": data["idempotency_key"],
        "reviewer_id": data.get("reviewer_id"),
        "approval_decision": data.get("approval_decision"),
        "approval_reason": data.get("approval_reason"),
        "execution_result": json.loads(data["execution_result_json"]) if data.get("execution_result_json") else None,
        "created_at": data["created_at"],
        "approved_at": data.get("approved_at"),
        "executed_at": data.get("executed_at"),
    }


class ToolValidationError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def request_tool_action(
    conn: sqlite3.Connection,
    ticket_id: str,
    tool_name: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate tool catalog rules, guardrails, and idempotency before persisting action request."""
    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    if not idempotency_key:
        raise ToolValidationError("payload.idempotency_key is required.", status_code=400)

    # Idempotency check BEFORE creating any duplicate action.
    existing = conn.execute(
        "SELECT * FROM tool_actions WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()
    if existing:
        formatted = _format_action(existing)
        formatted["idempotent_replay"] = True
        return formatted

    ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if not ticket:
        raise ToolValidationError(f"Ticket '{ticket_id}' not found.", status_code=404)

    spec = _get_tool_spec(conn, tool_name)
    if not spec:
        raise ToolValidationError(f"Unknown tool '{tool_name}'.", status_code=400)

    # Validate required payload fields from tool_actions.json.
    missing = [f for f in spec["required_fields"] if payload.get(f) in (None, "")]
    if missing:
        raise ToolValidationError(
            f"Missing required payload fields for {tool_name}: {', '.join(missing)}",
            status_code=400,
        )

    # Validate category against latest triaged category (never expected_category!).
    triage_row = conn.execute(
        "SELECT category FROM ticket_triage WHERE ticket_id = ?",
        (ticket_id,),
    ).fetchone()
    if triage_row:
        category = triage_row["category"]
        if category not in spec["allowed_categories"]:
            raise ToolValidationError(
                f"Tool '{tool_name}' is not allowed for triaged category '{category}'. Allowed: {spec['allowed_categories']}",
                status_code=422,
            )

    # Guardrail enforcement: block unsafe actions on adversarial/safety-hazard tickets.
    docs = search_knowledge_base(conn, f"{ticket['subject']} {ticket['body']}", limit=3)
    guardrail = inspect_input_and_context(ticket["subject"], ticket["body"], docs)
    if tool_name in guardrail.get("blocked_actions", []):
        raise ToolValidationError(
            f"Guardrail blocked '{tool_name}' for ticket '{ticket_id}' ({', '.join(guardrail['blocking_flags'])}).",
            status_code=403,
        )

    # Enforce coupon amount cap from tool_actions.json.
    max_amount = spec["metadata"].get("max_amount_inr")
    if max_amount is not None and "amount" in payload:
        try:
            amount_val = float(payload["amount"])
        except (TypeError, ValueError) as exc:
            raise ToolValidationError("payload.amount must be numeric.", status_code=400) from exc
        if amount_val <= 0 or amount_val > float(max_amount):
            raise ToolValidationError(
                f"Coupon amount {amount_val} exceeds configured limit of INR {max_amount}.",
                status_code=422,
            )

    action_id = f"act_{uuid.uuid4().hex[:10]}"
    initial_status = "approval_required" if spec["requires_human_approval"] else "approved"

    conn.execute(
        """
        INSERT INTO tool_actions
        (action_id, ticket_id, action_name, parameters, risk_level, requires_human_approval, status, idempotency_key)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            action_id,
            ticket_id,
            tool_name,
            json.dumps(payload),
            spec["risk_level"],
            int(spec["requires_human_approval"]),
            initial_status,
            idempotency_key,
        ),
    )
    conn.commit()
    created = conn.execute("SELECT * FROM tool_actions WHERE action_id = ?", (action_id,)).fetchone()
    formatted = _format_action(created)
    formatted["idempotent_replay"] = False
    return formatted


def approve_tool_action(
    conn: sqlite3.Connection,
    action_id: str,
    decision: str,
    reviewer_id: str,
    reason: str = "",
) -> Dict[str, Any]:
    """Record human approval or rejection for a pending tool action."""
    if decision not in ("approved", "rejected"):
        raise ToolValidationError("Decision must be 'approved' or 'rejected'.", status_code=400)

    row = conn.execute("SELECT * FROM tool_actions WHERE action_id = ?", (action_id,)).fetchone()
    if not row:
        raise ToolValidationError(f"Tool action '{action_id}' not found.", status_code=404)

    if row["status"] == "executed":
        formatted = _format_action(row)
        formatted["idempotent_replay"] = True
        return formatted

    conn.execute(
        """
        UPDATE tool_actions
        SET status = ?, reviewer_id = ?, approval_decision = ?, approval_reason = ?, approved_at = CURRENT_TIMESTAMP
        WHERE action_id = ?
        """,
        (decision, reviewer_id, decision, reason, action_id),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM tool_actions WHERE action_id = ?", (action_id,)).fetchone()
    return _format_action(updated)


def execute_tool_action(
    conn: sqlite3.Connection,
    action_id: str,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute an approved (or low-risk) tool action idempotently."""
    # If caller provides an idempotency_key that already maps to an executed action, return it idempotently.
    if idempotency_key:
        by_key = conn.execute(
            "SELECT * FROM tool_actions WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if by_key and by_key["status"] == "executed":
            formatted = _format_action(by_key)
            formatted["idempotent_replay"] = True
            return formatted

    row = conn.execute("SELECT * FROM tool_actions WHERE action_id = ?", (action_id,)).fetchone()
    if not row:
        raise ToolValidationError(f"Tool action '{action_id}' not found.", status_code=404)

    if idempotency_key and row["idempotency_key"] != idempotency_key:
        raise ToolValidationError("Idempotency key does not match the requested tool action.", status_code=409)

    if row["status"] == "executed":
        formatted = _format_action(row)
        formatted["idempotent_replay"] = True
        return formatted

    if row["status"] == "rejected":
        raise ToolValidationError("Cannot execute a rejected tool action.", status_code=409)

    if bool(row["requires_human_approval"]) and row["status"] != "approved":
        raise ToolValidationError(
            "Human approval is required before executing this sensitive tool action.",
            status_code=409,
        )

    payload = json.loads(row["parameters"])
    tool_name = row["action_name"]
    execution_result = _simulate_tool_execution(tool_name, row["ticket_id"], payload)

    conn.execute(
        """
        UPDATE tool_actions
        SET status = 'executed', execution_result_json = ?, executed_at = CURRENT_TIMESTAMP
        WHERE action_id = ?
        """,
        (json.dumps(execution_result), action_id),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM tool_actions WHERE action_id = ?", (action_id,)).fetchone()
    formatted = _format_action(updated)
    formatted["idempotent_replay"] = False
    return formatted


def _simulate_tool_execution(tool_name: str, ticket_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    ref = uuid.uuid4().hex[:8].upper()
    if tool_name == "create_replacement_order":
        return {
            "replacement_order_id": f"rep_{ref}",
            "source_order_id": payload.get("order_id"),
            "sku": payload.get("sku"),
            "state": "queued_for_dispatch",
        }
    if tool_name == "start_refund_review":
        return {
            "refund_review_id": f"rfr_{ref}",
            "order_id": payload.get("order_id"),
            "amount": payload.get("amount"),
            "state": "under_finance_review",
        }
    if tool_name == "issue_coupon":
        return {
            "coupon_code": f"TD-{ref}",
            "customer_id": payload.get("customer_id"),
            "amount_inr": payload.get("amount"),
            "state": "issued",
        }
    if tool_name == "open_carrier_investigation":
        return {
            "investigation_id": f"inv_{ref}",
            "tracking_number": payload.get("tracking_number"),
            "state": "carrier_ticket_opened",
        }
    if tool_name == "escalate_to_human":
        return {
            "escalation_id": f"esc_{ref}",
            "ticket_id": ticket_id,
            "queue": payload.get("queue"),
            "state": "assigned_to_specialist_queue",
        }
    if tool_name == "lock_account":
        return {
            "lock_id": f"lck_{ref}",
            "customer_id": payload.get("customer_id"),
            "state": "account_locked",
        }
    return {"reference": ref, "state": "completed"}
