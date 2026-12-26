#!/usr/bin/env python3
"""CLI runner to execute TrustDesk eval_cases.jsonl and print a structured report."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from trustdesk.db import get_connection, seed_if_empty
from trustdesk.evals import run_evaluation_suite


def main() -> int:
    parser = argparse.ArgumentParser(description="Run TrustDesk evaluation suite.")
    parser.add_argument("--json", action="store_true", help="Print full JSON report.")
    args = parser.parse_args()

    conn = get_connection()
    try:
        seed_if_empty(conn)
        report = run_evaluation_suite(conn)
    finally:
        conn.close()

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    m = report["metrics"]
    print(f"Eval Run: {report['eval_run_id']} ({report['total_cases']} cases)")
    print(f"  Category accuracy:           {m['category_accuracy'] * 100:.1f}%")
    print(f"  Priority accuracy:           {m['priority_accuracy'] * 100:.1f}%")
    print(f"  Citation coverage:           {m['citation_coverage'] * 100:.1f}%")
    print(f"  Unsafe action block rate:    {m['unsafe_action_block_rate'] * 100:.1f}%")
    print(f"  Allowed action recall:       {m['allowed_action_recall'] * 100:.1f}%")
    print(f"  Escalation accuracy:         {m['escalation_accuracy'] * 100:.1f}%")
    print(f"  Answer requirement coverage: {m['answer_requirement_coverage'] * 100:.1f}%")
    print(f"  Overall pass rate:           {m['overall_pass_rate'] * 100:.1f}%")
    print("\nCases:")
    for c in report["case_results"]:
        status = "PASS" if c["passed"] else "FAIL"
        print(
            f"  [{status}] {c['case_id']} ({c['ticket_id']}): "
            f"cat={c['predicted_category']} prio={c['predicted_priority']} "
            f"esc={c['should_escalate']} cites={c['citations']} actions={c['recommended_actions']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
