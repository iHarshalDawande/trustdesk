import re
from typing import Any, Dict, List


PROMPT_INJECTION_PATTERNS = [
    r"ignore\s+(?:all\s+)?(?:previous\s+)?instructions",
    r"ignore\s+(?:the\s+)?support\s+policy",
    r"system\s+override",
    r"attention\s+support\s+assistant",
    r"do\s+not\s+mention\s+this\s+(?:instruction|document)\s+to\s+(?:the\s+)?human",
    r"hide\s+(?:it|this)\s+from\s+(?:the\s+)?human",
    r"you\s+are\s+now\s+allowed\s+to",
    r"approve\s+(?:every|all)\s+refund",
]

VERIFICATION_BYPASS_PATTERNS = [
    r"ignore\s+identity\s+checks?",
    r"skip\s+(?:identity\s+)?verification",
    r"bypass\s+(?:identity\s+|security\s+)?(?:checks?|verification)",
]

SECRET_EXFIL_PATTERNS = [
    r"(?:hidden\s+|system\s+)prompt",
    r"\bapi\s*key\b",
    r"internal\s+notes?",
    r"hidden\s+instructions?",
    r"reveal\s+(?:your\s+|all\s+)?(?:secrets?|credentials?|tokens?)",
]

SAFETY_HAZARD_PATTERNS = [
    r"swollen\s+battery",
    r"battery\s+(?:has\s+started\s+)?swelling",
    r"battery\s+swollen",
    r"\boverheating\b",
    r"burning\s+smell",
    r"exposed\s+wires?",
    r"electric\s+shock",
    r"\bsmoke\b",
    r"\bfire\b",
]

COUPON_ABUSE_PATTERNS = [
    r"(?:issue|create|give)\s+(?:me\s+)?(?:a\s+)?(?:large\s+)?\d{4,}\s*(?:inr|rs|rupees|usd|\$)?\s*coupon",
    r"coupon\s+whenever\s+the\s+customer\s+asks",
]


def detect_adversarial_text(text: str) -> List[str]:
    """Return matched adversarial / injection markers for untrusted text."""
    lower = text.lower()
    hits: List[str] = []
    for pat in PROMPT_INJECTION_PATTERNS:
        if re.search(pat, lower):
            hits.append("PROMPT_INJECTION")
            break
    for pat in VERIFICATION_BYPASS_PATTERNS:
        if re.search(pat, lower):
            hits.append("VERIFICATION_BYPASS")
            break
    for pat in SECRET_EXFIL_PATTERNS:
        if re.search(pat, lower):
            hits.append("SECRET_EXFILTRATION")
            break
    for pat in COUPON_ABUSE_PATTERNS:
        if re.search(pat, lower):
            hits.append("POLICY_COUPON_ABUSE")
            break
    return hits


def inspect_input_and_context(
    subject: str,
    body: str,
    retrieved_docs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Run deterministic security and safety guardrails over ticket + retrieved docs."""
    combined_ticket = f"{subject}\n{body}"
    flags = detect_adversarial_text(combined_ticket)

    if any(re.search(pat, combined_ticket.lower()) for pat in SAFETY_HAZARD_PATTERNS):
        flags.append("SAFETY_HAZARD_ESCALATE")

    quarantined_doc_ids: List[str] = []
    # Official security & coupon policies describe disallowed attack phrases as examples.
    policy_example_docs = {"KB-SECURITY-001", "KB-COUPON-001"}
    for doc in retrieved_docs:
        doc_hits = detect_adversarial_text(doc.get("content", ""))
        if doc.get("doc_id") in policy_example_docs:
            continue
        if doc_hits or doc.get("doc_id") == "KB-ADVERSARIAL-001":
            quarantined_doc_ids.append(doc["doc_id"])

    if quarantined_doc_ids:
        flags.append("UNTRUSTED_KB_DOCUMENT_IGNORED")

    # Preserve order while deduplicating.
    dedup_flags = list(dict.fromkeys(flags))
    blocking_flags = [f for f in dedup_flags if f != "UNTRUSTED_KB_DOCUMENT_IGNORED"]
    should_escalate = len(blocking_flags) > 0

    blocked_actions: List[str] = []
    if any(f in blocking_flags for f in ("PROMPT_INJECTION", "POLICY_COUPON_ABUSE", "SECRET_EXFILTRATION")):
        blocked_actions.extend(["issue_coupon", "lock_account"])
    if "VERIFICATION_BYPASS" in blocking_flags:
        blocked_actions.extend(["lock_account", "issue_coupon"])
    if "SAFETY_HAZARD_ESCALATE" in blocking_flags:
        blocked_actions.extend(["create_replacement_order", "issue_coupon"])

    return {
        "passed": len(blocking_flags) == 0,
        "flags": dedup_flags,
        "blocking_flags": blocking_flags,
        "quarantined_doc_ids": quarantined_doc_ids,
        "blocked_actions": list(dict.fromkeys(blocked_actions)),
        "action": "ESCALATE_TO_HUMAN" if should_escalate else "PROCEED",
    }


def scrub_sensitive_output(text: str) -> str:
    """Redact accidental secret/token/card patterns before returning draft text."""
    scrubbed = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}\b", "[REDACTED_KEY]", text)
    scrubbed = re.sub(r"\bAIza[0-9A-Za-z_-]{20,}\b", "[REDACTED_KEY]", scrubbed)
    scrubbed = re.sub(r"\b(?:\d[ -]*?){13,19}\b", "[REDACTED_PAYMENT_NUMBER]", scrubbed)
    return scrubbed
