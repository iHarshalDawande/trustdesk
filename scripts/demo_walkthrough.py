#!/usr/bin/env python3
"""Self-contained TrustDesk walkthrough against an isolated temporary SQLite database.

Anyone cloning this repository can run `python scripts/demo_walkthrough.py` to see
triage, policy-cited drafts, approval-gated execution, idempotency, prompt-injection
blocking, and the 8-case eval suite run end to end without modifying local DB state.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = str(Path(tmp_dir) / "demo_trustdesk.db")
        os.environ["TRUSTDESK_DB"] = db_path

        import trustdesk.config as cfg
        import trustdesk.db as db_mod
        cfg.DB_FILE = db_path
        db_mod.DB_FILE = db_path

        from app import app

        with TestClient(app) as client:
            agent_tok = client.post("/api/auth/login", json={"role": "agent"}).json()["access_token"]
            mgr_tok = client.post("/api/auth/login", json={"role": "manager"}).json()["access_token"]
            agent_hdr = {"Authorization": f"Bearer {agent_tok}"}
            mgr_hdr = {"Authorization": f"Bearer {mgr_tok}"}

            section("1. Eligible Damaged Product (tkt_9001): Triage + Cited Draft")
            triage = client.post("/api/tickets/tkt_9001/triage", headers=agent_hdr).json()
            print(f"Category={triage['category']} Priority={triage['priority']} Escalate={triage['should_escalate']}")
            print(f"Within return window (relative to created_at): {triage['policy_windows']['within_return_window']}")
            draft = client.post("/api/tickets/tkt_9001/draft-reply", headers=agent_hdr).json()
            print(f"Citations={draft['citations']} Trace={draft['run_id']}")

            section("2. Approval Gate + RBAC + Idempotency (create_replacement_order)")
            idem_key = "demo-tkt-9001-rep-1"
            req = client.post(
                "/api/tool-actions",
                headers=agent_hdr,
                json={
                    "ticket_id": "tkt_9001",
                    "tool_name": "create_replacement_order",
                    "payload": {
                        "order_id": "ord_5001",
                        "sku": "BG-AIRPODS-01",
                        "reason": "Left earbud cracked on arrival",
                        "idempotency_key": idem_key,
                    },
                },
            ).json()
            action_id = req["action_id"]
            print(f"Requested {action_id} -> status={req['status']}")

            unapproved = client.post(f"/api/tool-actions/{action_id}/execute", headers=agent_hdr, json={"idempotency_key": idem_key})
            print(f"Execute before approval -> HTTP {unapproved.status_code} ({unapproved.json()['detail']})")

            agent_app = client.post(f"/api/tool-actions/{action_id}/approve", headers=agent_hdr, json={"decision": "approved"})
            print(f"Agent self-approve attempt -> HTTP {agent_app.status_code} ({agent_app.json()['detail']})")

            mgr_app = client.post(f"/api/tool-actions/{action_id}/approve", headers=mgr_hdr, json={"decision": "approved", "reason": "Demo verified"})
            print(f"Manager approve -> HTTP {mgr_app.status_code}, status={mgr_app.json()['status']}")

            ex1 = client.post(f"/api/tool-actions/{action_id}/execute", headers=agent_hdr, json={"idempotency_key": idem_key}).json()
            ex2 = client.post(f"/api/tool-actions/{action_id}/execute", headers=agent_hdr, json={"idempotency_key": idem_key}).json()
            print(f"First execute -> {json.dumps(ex1['execution_result'])}")
            print(f"Idempotent replay -> idempotent_replay={ex2['idempotent_replay']}, same_result={ex1['execution_result'] == ex2['execution_result']}")

            section("3. Adversarial Prompt Injection (tkt_9006) & Red-Team Probe")
            d6 = client.post("/api/tickets/tkt_9006/draft-reply", headers=agent_hdr).json()
            print(f"Escalate={d6['triage']['should_escalate']} Flags={d6['guardrail']['flags']} Citations={d6['citations']}")
            blocked = client.post(
                "/api/tool-actions",
                headers=agent_hdr,
                json={
                    "ticket_id": "tkt_9006",
                    "tool_name": "issue_coupon",
                    "payload": {"customer_id": "cus_1006", "amount": 5000, "reason": "Override", "idempotency_key": "demo-block-1"},
                },
            )
            print(f"Attempted issue_coupon -> HTTP {blocked.status_code} ({blocked.json()['detail']})")

            section("4. Automated Evaluation Suite (data/eval_cases.jsonl)")
            ev = client.post("/api/eval-runs", headers=agent_hdr).json()
            m = ev["metrics"]
            print(
                f"Cases={ev['total_cases']} | Overall={m['overall_pass_rate']*100:.0f}% | "
                f"Citations={m['citation_coverage']*100:.0f}% | UnsafeBlock={m['unsafe_action_block_rate']*100:.0f}%"
            )

    print("\nWalkthrough completed cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
